# Multi-BT-Speaker

macOS 多蓝牙音箱家庭影院系统 — 基于 [AudioRouterNow](https://github.com/mauriciomorkun/AudioRouterNow) 扩展。

> 将闲置蓝牙音箱变成多声道家庭影院，支持延迟同步、声道分离和频段分离。

---

## 功能概览

| 功能 | 说明 |
|------|------|
| **多设备同时输出** | 多个蓝牙音箱同时播放同一音频 |
| **延迟同步** | 每个设备独立调节延迟 (0-500ms)，补偿蓝牙编码延迟差异 |
| **声道分离** | 左/右声道分别送到不同音箱，模拟环绕声 |
| **频段分离** | 低频送到低音炮，中高频送到主音箱 (crossover 20-20000Hz) |
| **独立音量控制** | 每个设备独立音量 |
| **测试音校准** | 440Hz 正弦波，辅助用户校准延迟 |
| **配置持久化** | 所有设置自动保存，重启后恢复 |

---

## 工作原理

```
系统音频 (任意 App)
    │
    ▼
HAL Driver (虚拟音频设备 "Audio Router")
    │  POSIX SHM ring buffer (lock-free, ~170ms)
    ▼
Helper Daemon (C, RT-safe)
    │  Per-device IOProc 处理管道:
    │
    ├─► [延迟缓冲] 用户可调 0-500ms, crossfade 平滑过渡
    ├─► [声道分离] stereo / left / right / mono
    ├─► [频段分离] IIR Butterworth 低通/高通
    ├─► [音量控制] Per-device Q16
    │
    ├──► 蓝牙音箱 A (左声道, +200ms)
    ├──► 蓝牙音箱 B (右声道, +150ms)
    └──► 低音炮 (低通 <200Hz, +180ms)

菜单栏 App (Python/rumps) ──── JSON Socket ────► Helper
```

### 物理约束

蓝牙音频延迟是不可消除的物理限制:

| 编解码器 | 典型延迟 | 说明 |
|---------|---------|------|
| SBC | 150-200ms | 默认编码，所有蓝牙设备支持 |
| AAC | 80-120ms | Apple 设备常用 |
| aptX | 40-60ms | 高通方案 |
| LDAC | 30-50ms | 索尼方案 |

系统提供 **用户手动校准的延迟滑块** 来补偿这些差异。

---

## 系统要求

- macOS 11 (Big Sur) 或更高版本
- Xcode Command Line Tools (`xcode-select --install`)
- Python 3.9+ (菜单栏 App)
- 多个蓝牙音箱或音频设备

---

## 构建

### 1. 克隆仓库

```bash
git clone <repo-url> multi-bt-speaker
cd multi-bt-speaker/AudioRouterNow
```

### 2. 构建 Helper

```bash
cd helper
make
# 输出: build/AudioRouterNowHelper
```

### 3. 构建 Driver Bundle

```bash
cd ../driver
make build
# 输出: build/AudioRouterNow.driver/
```

### 4. 安装 Driver (需要 sudo)

```bash
sudo make install
sudo make reload   # 重启 coreaudiod 加载驱动
```

### 5. 启动 Helper

```bash
./helper/build/AudioRouterNowHelper
# 或指定设备 UID:
./helper/build/AudioRouterNowHelper <device-uid-1> [<uid-2> ...]
```

### 6. 启动菜单栏 App

```bash
cd ../engine
python3 -m menu_bar_app
```

---

## 测试

### C 单元测试（DSP 核心）

覆盖 `helper/dsp.h`（延迟线 / crossfade / 声道路由 / 频段分离 / 5.1 软限幅下混 / 声道提取）与 `helper/shared_ring.h`（SPSC 环形缓冲），纯 C11、无需 CoreAudio：

```bash
cd helper
make test
# 输出: 10811 checks, 0 failures
```

### Python 引擎测试（配置协议 / 多声道配置 / 校准算法）

```bash
cd engine
python3 -m pytest             # 69 tests（需要 pytest / pytest-cov）
python3 -m pytest --cov=.     # 覆盖率报告
```

`test_helper_client.py` 用 mock UNIX socket server 验证 Python 与 C Helper 之间的 JSON-Lines 协议（`set_delay` / `set_multichannel` / `test_tone` / auth-token 重试 / UTF-8 UID 等）。

---

## 使用指南

### 基本设置

1. 启动后，菜单栏出现 🔇 图标
2. 点击图标，勾选要同时播放的蓝牙音箱
3. 点击 "System Audio → Audio Router" 将系统音频切换到虚拟设备
4. 播放音乐 — 所有选中的音箱同时发声

### 延迟校准

不同蓝牙设备的编码延迟不同，需要手动校准。**注意方向：延迟缓冲只能把声音推后、不能提前 —— 所以要给“更快”的设备加延迟，让它们等最慢的设备。**

1. 在菜单栏 App 中，展开设备子菜单
2. 点击 **Test Tone** — 设备播放 440Hz 测试音 (2秒)
3. 用手机录音 App 同时录制多个音箱的测试音
4. 回放录音，观察波形的时间差，找到**最慢**的设备（通常是有最大蓝牙编码延迟的那个）
5. 把最慢设备的 **Delay** 设为 0，给其他每个设备设置它们与最慢设备的差值（如最慢比有线音箱晚 180ms，则有线音箱设 180ms）
6. 重复测试直到声音同步

**参考（蓝牙设备自身编码延迟，用于计算差值）:**

| 设备类型 | 典型编码延迟 |
|---------|---------|
| AAC 蓝牙 (AirPods 等) | 80-120ms |
| SBC 蓝牙 (大多数音箱) | 150-200ms |
| aptX 蓝牙 | 40-60ms |
| LDAC 蓝牙 | 30-50ms |
| 有线音箱 | ≈0ms |

例如：SBC 蓝牙音箱（~180ms）+ 有线音箱（~0ms）→ 蓝牙设 **0ms**，有线设 **180ms**。
自动校准（菜单 → 校准）会直接给出正确的推荐值，无需手算。

### 声道分离

将立体声拆分到两个音箱，模拟环绕声:

1. 展开设备 A 的 **Channel** 子菜单，选择 **Left**
2. 展开设备 B 的 **Channel** 子菜单，选择 **Right**
3. 设备 A 只播放左声道，设备 B 只播放右声道

**声道选项:**

| 选项 | 行为 |
|------|------|
| Stereo | 原始立体声 (默认) |
| Left | 两个声道都输出左声道 |
| Right | 两个声道都输出右声道 |
| Mono | 左右声道混合为单声道 |

### 频段分离 (低音炮模式)

将低频送到专门的低音音箱:

1. 展开低音炮设备的 **Crossover** 子菜单
2. 选择 **Low Pass** — 设备只播放低频 (<200Hz)
3. 主音箱选择 **High Pass** — 只播放中高频 (≥200Hz)

---

## 配置文件

### 全局配置

`~/.audiorouter/config.json` — 应用级设置 (采样率、安全模式等)

### Per-Device 配置

`~/.audiorouter/devices.json` — 每个设备的独立设置:

```json
{
  "devices": {
    "XX-XX-XX-XX-XX-XX:output": {
      "name": "音箱 A",
      "delay_ms": 200,
      "volume": 0.8,
      "channel_route": "left",
      "crossover": "full",
      "crossover_freq_hz": 200
    },
    "YY-YY-YY-YY-YY-YY:output": {
      "name": "音箱 B",
      "delay_ms": 150,
      "volume": 0.6,
      "channel_route": "right",
      "crossover": "full",
      "crossover_freq_hz": 200
    },
    "ZZ-ZZ-ZZ-ZZ-ZZ-ZZ:output": {
      "name": "低音炮",
      "delay_ms": 180,
      "volume": 1.0,
      "channel_route": "mono",
      "crossover": "lowpass",
      "crossover_freq_hz": 200
    }
  }
}
```

### Config Socket 命令

Helper 通过 Unix Domain Socket 接受 JSON-Lines 命令:

```bash
# 设置延迟
{"cmd":"set_delay", "token":"...", "uid":"XX-XX-...", "delay_ms":200}

# 设置声道路由
{"cmd":"set_channel_route", "token":"...", "uid":"XX-XX-...", "route":"left"}

# 设置频段分离
{"cmd":"set_crossover", "token":"...", "uid":"XX-XX-...", "type":"lowpass", "freq_hz":200}

# 播放测试音
{"cmd":"test_tone", "token":"...", "uid":"XX-XX-...", "freq_hz":440, "duration_ms":2000}

# 查询状态
{"cmd":"get_status"}
```

---

## 项目结构

```
multi-bt-speaker/
├── DEVELOPMENT_PLAN.md          # 开发计划
├── README.md                    # 本文档
└── AudioRouterNow/              # 基于 AudioRouterNow (GPL-3.0)
    ├── helper/
    │   ├── AudioRouterNowHelper.c   # Helper Daemon (C, 3500+ 行)
    │   ├── shared_ring.h            # Lock-free SPSC Ring Buffer
    │   └── Makefile
    ├── driver/
    │   ├── src/AudioRouterNowDriver.c  # HAL AudioServerPlugin
    │   ├── resources/Info.plist
    │   └── Makefile
    ├── engine/
    │   ├── menu_bar_app.py           # 菜单栏 UI (Python/rumps)
    │   ├── helper_client.py          # Helper Socket 客户端
    │   ├── device_config.py          # Per-Device 配置持久化
    │   ├── device_manager.py         # CoreAudio 设备管理
    │   └── ...
    └── ...
```

---

## 技术细节

### 音频处理管道 (IOProc, RT-safe)

所有 DSP 操作都在 CoreAudio RT 线程执行，满足 RT-safe 约束:

- **无 malloc/free** — 所有缓冲区嵌入结构体 (BSS)
- **无 mutex** — 使用 `_Atomic` 原子操作
- **无 syscall** — 纯计算
- **无 printf** — 纯数据处理

### 延迟缓冲

- 嵌入式循环缓冲区 (`float delay_buf[16384]`, 64KB/device)
- Crossfade 平滑过渡 (~10ms)，延迟值改变时无爆音
- 预填充静音，首次激活无杂音

### 频段分离

- 一阶 IIR Butterworth 滤波器 (单极点)
- 低通: 提取 < cutoff 频率
- 高通: 提取 ≥ cutoff 频率
- 持久化滤波器状态，跨 IOProc 调用保持连续

### 安全

- Auth Token (64 Hex, /dev/urandom) 保护 config socket
- Constant-time token 比较，防止 timing side-channel
- Lock 文件防多实例冲突
- `O_NOFOLLOW` 防 symlink 攻击
- `~/.audiorouter/` 目录权限 0700

---

## 已知限制

- **蓝牙延迟不可自动检测** — 必须手动校准
- **延迟可能漂移** — 长时间播放后可能需要重新校准
- **最大 8 个输出设备** — 受 `MAX_OUTPUTS` 限制
- **48kHz 采样率最佳** — 其他采样率通过 SRC 适配，可能引入微小误差

---

## 致谢

- [AudioRouterNow](https://github.com/mauriciomorkun/AudioRouterNow) by Mauricio Morkun — 基础架构
- [PairPods](https://github.com/wozniakpawel/PairPods) — 参考实现
- Apple CoreAudio / Accelerate 框架文档

---

## 许可证

基于 AudioRouterNow 的 GPL-3.0 许可证。
