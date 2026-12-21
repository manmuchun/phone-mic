# PhoneMic — 把安卓手机当作电脑的麦克风（Windows / macOS）

## 先说清楚：拿到的是什么、怎么用

| 端 | 文件 | 怎么用 |
| --- | --- | --- |
| Windows 电脑 | `1_Windows端/PhoneMic.exe`（已打包，约 12 MB） | **双击运行**，不用装 Python / 不用装其它东西；全新高级感界面（浅灰渐变 + 圆角卡片 + 胶囊按钮） |
| 安卓手机 | 需要 APK | 用 **GitHub Actions 自动打包**（网页点一下，约 10 分钟拿到 `app-debug.apk`）；或 Android Studio 点 Run；或临时用现成 App（见文末） |
| Mac 电脑 | 需要 .app | 同样用 **GitHub Actions** 生成（或 Mac 上用 Xcode 打开工程 Run）；本机是 Windows、无 Xcode，不能在这里出 .app |

> 之前交付过“源码工程”，容易看不懂，所以现在：**Windows 直接给 EXE**；安卓 APK 与 macOS App 交给 GitHub 网页自动编译，下载即用。

---

## 一、使用流程（图标 → 授权 → 大圆点一下开麦，再点一下关麦）

1. 电脑端和手机端都打开 PhoneMic。
2. 两端首页互相显示**设备卡片/图标**（手机看到 `Win-电脑名` / `Mac-电脑名`；电脑看到 `PhoneMic-手机型号`；手动添加的也会显示）。
3. **点一下对方图标**（任一边点都行）→ 手机首次会请求**麦克风权限** → 两进入说话界面（中间一个大圆）。
4. **点一下手机上的大圆 = 开启麦克风并持续发送**（圆变色，显示“正在说话 · 点一下关闭”）；**再点一下 = 关闭**。
5. 电脑端的大圆会随手机音量发光、显示“手机正在说话…”。声音写入电脑的**虚拟声卡**；其它软件（微信 / 腾讯会议 / Zoom / OBS / 系统录音）把麦克风选成：
   - Windows：**`CABLE Output`**
   - macOS：**`BlackHole 2ch`**
6. **不用的时候系统保持原样**：本程序从不修改系统的默认输出 / 默认输入设备。虚拟声卡只在本程序“使用虚拟声卡”模式且正在说话时被写入；退出说话界面立即回到原来的状态。

## 二、支持哪些连接方式（不一定同一个网络）

| 方式 | 是否需要设置 | 说明 |
| --- | --- | --- |
| **同一 Wi‑Fi** | 不需要 | 自动发现（mDNS），两端首页直接出现对方图标 |
| **USB 数据线（adb 隧道）** | 手机开「USB 调试」并允许本机；电脑装有 adb | 电脑端自动为每台手机建立 `adb forward` 隧道并出现「USB 数据线」卡片；adb 可装 `Android Platform Tools`（或 Android Studio 自带） |
| **USB 网络共享** | 手机开「USB 网络共享」 | 电脑会多一张网卡；在端首页点「+ 手动连接手机（输入 IP）」/手机端点「+ 手动连接电脑」，填对方显示的 IP（端口 50007） |
| **蓝牙网络共享（PAN）** | 手机与电脑先蓝牙配对，再开「蓝牙网络共享」 | 相当于通过蓝牙建立局域网；同样用“手动连接”填对方 IP |
| **热点 / 跨网段** | 让电脑连手机热点 | 同上，手动输入对方 IP |
| **蓝牙“直接”传音频** | — | ❌ 系统不允许第三方应用用蓝牙（HFP/A2DP）传麦克风音频；蓝牙只能用来建立网络（网络共享）或触发打开 App |

> 每个端的首页都会显示**本机 IP**（Windows 顶栏右上角、macOS 顶栏、安卓首页“本机 IP”标签），照着填就能连。

## 三、Windows 电脑端（现在就能用）

1. 打开 `1_Windows端/`，**双击 `PhoneMic.exe`**（或双击 `run.bat`）。
   - 首次如弹 Windows 防火墙提示：勾「专用网络」并允许。
   - 首次被杀毒软件拦：选“信任/允许”（PyInstaller 打包的 Python 程序偶发误报）。
2. 首页样式：浅灰渐变背景、左上品牌 + 「设备 / 虚拟麦克风」胶囊标签、设备圆角卡片、「+ 手动连接手机（输入 IP）」深色胶囊按钮。
3. **虚拟声卡有两个独立区域**（在「虚拟麦克风」页）：
   - **当前输出目标（仅本程序）**：可在「使用虚拟声卡（作为麦克风）」与「切回默认输出（仅监听）」之间切换——这只影响本程序播到哪里，**不修改系统默认设备**；
   - **虚拟声卡驱动（独立功能）**：「一键安装」或「卸载驱动」，一次管理员授权；安装/卸载同样**不修改系统默认设备**。卸载时若正在使用，会先自动停用并切回默认输出。
   - 离线安装：把 `VBCABLE_Driver_Pack*.zip` 放到 `1_Windows端/` 再点安装。
4. 其它软件里麦克风选 **`CABLE Output`**（注意：`CABLE Input` 是播放侧，`CABLE Output` 才是录音侧）。

> `1_Windows端/phonemic.py` 是同一程序的源码（单文件、零第三方依赖）。`PhoneMic.exe --selftest` 可无界面自检（帧解析、重采样、环形缓冲、mDNS 编解码、连接辅助、输出切换、waveOut 设备枚举），`--uitest` 可自检界面构建。

## 四、安卓手机端（拿 APK 的三种办法）

### 方法 A：GitHub 网页自动打包（推荐，不用装开发工具）

1. 注册/登录 GitHub，新建仓库；用 **Add file → Upload files** 把本项目整个文件夹（含 `2_Android手机端`、`3_macOS端`、`.github`）上传并 Commit。
2. 仓库 → **Actions** → 左侧 **自动打包（安卓 APK + macOS App）** → **Run workflow**。
3. 等几分钟，在本页最下方 **Artifacts** 下载 **`PhoneMic-Android-APK`**，解压得到 `app-debug.apk`。
4. 传到手机安装（允许“未知来源”），打开后允许 **麦克风** 权限（部分手机还请求「附近设备/位置信息」，也允许，用于 Wi‑Fi 发现）。
5. 首页：高级感样式（渐变背景、圆角电脑卡片、深色胶囊“+ 手动连接电脑（输入 IP）”、本机 IP 标签）；点电脑卡片或手动连接 → 进入大圆界面 → **点一下开麦，再点一下关麦**。
   - 传输时保持 App 前台（已强制屏幕常亮）。

### 方法 B：Android Studio 本地编译

用 Android Studio 打开 `2_Android手机端/`。若提示缺 `gradle-wrapper.jar` / `gradlew`：在 *Settings → Build Tools → Gradle* 改用 **Studio 自带 Gradle**，或从任意新工程复制 wrapper 文件；手机开 USB 调试后点 Run。

### 方法 C：临时替代（不想折腾）

直接用现成 App：**WO Mic**（安卓 + Windows/Mac 客户端）或 **AudioRelay**（安卓 + Windows/Mac）。它们自带两端，不需要本项目的电脑端；Mac 上通常仍需要安装 BlackHole 才能被其它软件当麦克风。

## 五、macOS 端（Mac mini 用）

### 拿 .app

- **GitHub Actions**：同方法 A 的一次 Workflow 会同时产出 **`PhoneMic-macOS-App`**；解压得 `PhoneMicMac.app` → 拖到「应用程序」→ 首次**右键 → 打开**（或 `xattr -dr com.apple.quarantine /Applications/PhoneMicMac.app`）。产物为 ad-hoc 临时签名，Gatekeeper 会拦一次，右键打开即可；首次运行允许「本地网络」。
- **Xcode**：打开 `3_macOS端/PhoneMicMac.xcodeproj`，选 Team，Run。

### 界面与功能（与 Windows 一致）

- 浅灰渐变背景 + 胶囊顶栏（设备 / 虚拟麦克风）+ 圆角设备卡片 + 手动连接面板。
- 「虚拟麦克风」页拆成两块：
  1. **当前输出目标（仅本程序）**：「使用虚拟声卡（作为麦克风）」↔「切回默认输出（仅监听）」；
  2. **驱动管理（独立功能）**：「一键安装虚拟麦克风（需管理员授权）」↔「卸载虚拟麦克风驱动（需管理员授权）」；安装/卸载都不修改系统默认设备，卸载前若正在使用会先停用并切回原输出。
- 离线内嵌安装包：把 `BlackHole2ch-*.pkg` 放进 Target → Build Phases → **Copy Bundle Resources**（或放 `.app` 同目录），安装时优先使用本地包。
- 其它软件把输入设备选 **`BlackHole 2ch`**。

---

## 六、目录结构

```
.
├── README.md
├── 1_Windows端/
│   ├── PhoneMic.exe        ← 双击运行（已打包，含新 UI / 连接增强 / 功能拆分）
│   ├── run.bat             ← 双击也行（优先启动 EXE）
│   └── phonemic.py         ← 源码（单文件、零第三方依赖）
├── 2_Android手机端/         ← Android Studio 工程 / CI 打包
│   ├── settings.gradle.kts / build.gradle.kts / gradle.properties
│   ├── gradle/wrapper/gradle-wrapper.properties
│   └── app/…/MainActivity.kt（单文件：界面 + 发现 + 连接 + 点击开关 + 手动 IP）
├── 3_macOS端/
│   ├── PhoneMicMac.xcodeproj/
│   ├── Info.plist / PhoneMicMac.entitlements
│   └── PhoneMic/ (PhoneMicApp.swift / Session.swift / ContentView.swift)
└── .github/workflows/build.yml   ← 一键自动打包：安卓 APK + macOS App
```

## 七、三端协议（想自己改时看）

- mDNS 服务类型 `_phonemic._tcp`，TCP 端口 **50007**；服务名前缀：手机 `PhoneMic-<型号>`、Mac `Mac-<主机名>`、Windows `Win-<主机名>`。
- 两端都监听 50007，谁点对方图标谁发起连接；连上后互发 `HELLO <服务名>\n`。
- 手机**开麦期间持续发送**二进制帧：`[UInt32 样本数][UInt32 采样率][UInt32 声道数][Int16 PCM...]`（全小端，12 字节头，48kHz 单声道，960 样本/包）。
- 再点一次大圆停止发帧；断开后双方回首页。

## 八、还能优化什么（已做 / 建议）

**本次已做**
- 高级感 UI（三端统一：渐变背景、圆角卡片、胶囊按钮、渐变光环大圆）。
- 连接方式扩展：USB 数据线 adb 隧道、手动 IP 连接、显示本机 IP（覆盖 USB/蓝牙网络共享、热点、跨网段）。
- 虚拟声卡功能拆分：输出目标切换与驱动安装/卸载互不绑定；不修改系统默认设备，未使用时系统保持原样。
- Windows EXE 零第三方依赖（内置 mDNS + 系统 waveOut），`--selftest` / `--uitest` 双自检。

**建议后续（未做）**
- 断线自动重连、记忆上次设备；连接质量/延迟显示。
- Opus/AAC 压缩（省流量）、噪声抑制/回声消除、增益调节、静音检测。
- 系统托盘/菜单栏常驻、开机自启、锁屏/后台保活（安卓前台 Service）。
- USB 网络共享/蓝牙 PAN 下的自动发现（目前用手动 IP 最稳）。
- 多手机切换、管理员免授权安装（需要签名分发 / Kernel 扩展替代方案）、自动更新。

## 九、常见问题

| 现象 | 处理 |
| --- | --- |
| 双击 PhoneMic.exe 没反应/被杀软拦 | 选“信任/允许”；或改用 `python 1_Windows端/phonemic.py` |
| 搜不到设备 | ① 同一 Wi‑Fi 且非访客网络/AP 隔离、关闭手机 VPN；② Windows 防火墙允许 `PhoneMic.exe`；③ Mac 系统设置 → 隐私与安全性 → 本地网络 允许 PhoneMic；④ 安卓给「附近设备/位置信息」权限；⑤ 改用手动 IP（USB/蓝牙网络共享） |
| 手动连接失败 | 确认对方 App 在运行、IP 正确（首页会显示）、端口 50007 没被占用；USB 数据线方式需 adb 且手机已授权调试 |
| 点大圆没反应/提示未授权 | 设置→应用→PhoneMic→权限 允许麦克风；断开蓝牙耳机（可能占用麦克风） |
| 电脑端发光但其它软件没声音 | 麦克风选 `CABLE Output`（Windows）/`BlackHole 2ch`（macOS），别选 `CABLE Input`（那是播放侧） |
| 虚拟声卡下载失败 | 手动下载 `VBCABLE_Driver_Pack*.zip` 放 `1_Windows端/`；Mac 放 `BlackHole2ch-*.pkg` 到 .app 同目录或 Bundle 资源 |
| 卸载后其它软件没声音 | 把之前选过虚拟声卡的软件麦克风改回原设备 |
| GitHub Actions 失败 | 看失败步骤日志；常见是 `.github` 文件夹没上传，或改了 `2_Android手机端` 目录名 |
| Mac .app 打不开 | 右键→打开，或 `xattr -dr com.apple.quarantine`；仍不行用 Xcode 自己 Run |

## 十、验证状态

- **Windows**：`PhoneMic.exe` 已重新打包并实测 `--selftest`（退出码 0：帧解析、重采样、环形缓冲、mDNS 编解码、连接辅助、输出切换、waveOut 设备）与 `--uitest`（退出码 0：三页界面构建）。
- **Android / macOS**：已通过静态检查（Manifest/plist/pbxproj/Gradle/源码括号平衡/关键符号/三端协议常量）；**未在真实 IDE 编译**（本机无 Android SDK 与 Xcode、无法联网）。如 Actions 或 IDE 首次编译报错，把日志发来即可修。
- 仅支持同一局域网或能互通的网络路径（Wi‑Fi / USB 数据线 adb / USB 或蓝牙网络共享 / 热点）；蓝牙不能直接传音频。
- 音频 48kHz 单声道 16bit，局域网延迟约几十毫秒；点一下开麦、再点一下关麦。
