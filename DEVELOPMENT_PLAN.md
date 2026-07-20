# Multi-BT-Speaker: macOS 多蓝牙音箱家庭影院系统

## 开发计划 v1.0

---

## 一、第一性原理分析

### 1.1 需求的本质

**表层需求：** 用闲置蓝牙音箱看电影，获得多声道体验。

**本质需求拆解：**

| 层级 | 需求 | 为什么需要 |
|------|------|-----------|
| L1 | 系统音频拦截 | macOS 只能输出到一个设备，需要虚拟设备拦截所有音频 |
| L2 | 多设备同时输出 | 多个蓝牙音箱同时播放同一音频 |
| L3 | 延迟同步 | 蓝牙编码延迟（50-300ms）导致不同音箱声音不同步 |
| L4 | 独立音量控制 | 不同音箱灵敏度不同，需要独立调节 |
| L5 | 声道分离 | 左/右声道分别送到不同音箱，模拟环绕声 |
| L6 | 频段分离 | 低频送到专门的低音音箱（分频器） |

### 1.2 物理约束

**蓝牙音频延迟是不可消除的物理限制：**

| 编解码器 | 典型延迟 | 说明 |
|---------|---------|------|
| SBC | 150-200ms | 默认编码，所有蓝牙设备支持 |
| AAC | 80-120ms | Apple 设备常用 |
| aptX | 40-60ms | 高通方案 |
| LDAC | 30-50ms | 索尼方案 |

**关键结论：**
- 延迟因设备/编解码器/信号强度而异，**自动检测不可靠**
- 必须提供**用户手动校准的延迟滑块**
- 延迟值在会话期间可能轻微漂移，需要**平滑过渡**而非突变

### 1.3 macOS 音频子系统约束

```
macOS 音频栈：
┌─────────────────────────────────────────────┐
│  应用层 (VLC, Chrome, Netflix...)           │
├─────────────────────────────────────────────┤
│  CoreAudio Framework                        │
├─────────────────────────────────────────────┤
│  coreaudiod (系统守护进程)                   │
├─────────────────────────────────────────────┤
│  HAL (Hardware Abstraction Layer)           │
│  ┌─────────────┐  ┌──────────────────────┐ │
│  │ 物理设备     │  │ AudioServerPlugin    │ │
│  │ (蓝牙/USB)  │  │ (虚拟设备, 无需kext) │ │
│  └─────────────┘  └──────────────────────┘ │
└─────────────────────────────────────────────┘
```

**macOS 的限制：**
- 系统只能输出到一个默认设备
- Aggregate Device 可以合并多个设备，但**不支持 per-device delay**
- 要实现 per-device delay，必须用 **HAL AudioServerPlugin** 创建虚拟设备
- AudioServerPlugin 不需要 kernel extension，不需要重启

---

## 二、现有项目分析

### 2.1 AudioRouterNow（最终选择）

**仓库：** github.com/mauriciomorkun/AudioRouterNow
**协议：** GPL-3.0
**语言：** C (Driver + Helper) + Python (UI)

**架构：**
```
┌──────────────────┐     POSIX SHM      ┌───────────────────┐
│ AudioRouterNow   │  ───────────────►   │ AudioRouterNow    │
│ Driver (HAL)     │   lock-free SPSC    │ Helper (C daemon) │
│ 2012 行 C        │   ring buffer       │ 3021 行 C         │
└──────────────────┘                     └───────┬───────────┘
                                                  │
                              ┌────────────────────┼────────────────────┐
                              │                    │                    │
                         ┌────▼────┐          ┌────▼────┐          ┌────▼────┐
                         │ BT 音箱A │          │ BT 音箱B │          │ 有线音箱 │
                         │ (IOProc) │          │ (IOProc) │          │ (IOProc) │
                         └─────────┘          └─────────┘          └─────────┘

                         Python 菜单栏 App
                              │
                         config socket (JSON)
                              │
                         ┌────▼────┐
                         │  Helper  │
                         └─────────┘
```

**已实现的功能：**
- ✅ HAL 虚拟音频设备（无需 kext）
- ✅ lock-free SPSC 环形缓冲区（POSIX SHM）
- ✅ 多设备同时输出（最多 8 个）
- ✅ per-device IOProc（每个设备独立的音频回调）
- ✅ 自适应 SRC（采样率转换，PI 控制器）
- ✅ 热插拔检测和自动恢复
- ✅ Pre-roll 机制（防止启动时爆音）
- ✅ Stall 检测和自愈
- ✅ per-device 音量控制
- ✅ Config socket JSON 协议（Python ↔ C 通信）

**已尝试但被 revert 的功能：**
- ❌ 蓝牙延迟补偿（commit 9d4b177，因固定 200ms 不适用被 revert）

**Revert 原因分析（从 commit a0ecbe2）：**
1. 固定 200ms 延迟不适用所有设备（Soundcore Sport X10 只有 120ms）
2. 热插拔时延迟突变产生可听伪影
3. 零初始化缓冲区导致首次激活有杂音

### 2.2 PairPods（参考实现）

**仓库：** github.com/wozniakpawel/PairPods
**协议：** MIT
**语言：** Swift/SwiftUI
**代码量：** 2400 行

**架构：**
```
AudioDeviceManager
    │
    ▼
AudioHardwareCreateAggregateDevice  ← Apple 原生 API
    │
    ▼
多蓝牙设备作为 Aggregate Device 的子设备
    │
    ▼
系统输出到 Aggregate Device → 自动分流到所有子设备
```

**为什么不适合二次开发：**
- Aggregate Device API **不支持 per-device delay**
- 要加延迟需要重写整个音频管道
- 代码量虽小，但架构限制太大

### 2.3 其他项目参考价值

| 项目 | 参考价值 |
|------|---------|
| **pipewire-multi-output** (Linux) | 架构设计：null sink → per-device loopback + delay |
| **MDE (Mix Desk EQ)** | DSP 设计：per-bus delay + EQ |
| **Audio Splitter (Chrome)** | UI 设计：per-device delay 滑块 + 测试音 |
| **VolumeSync** | Aggregate Device 音量控制 |

---

## 三、技术架构设计

### 3.1 系统架构

```
┌─────────────────────────────────────────────────────────────────┐
│                        用户空间                                  │
│                                                                  │
│  ┌─────────────────┐    JSON config     ┌──────────────────┐   │
│  │ SwiftUI 菜单栏   │ ────────────────► │ Helper (C daemon) │   │
│  │ macOS App        │ ◄──────────────── │                  │   │
│  │                  │    status/diag     │  ┌────────────┐  │   │
│  │ • 设备选择       │                    │  │ DSP 处理层  │  │   │
│  │ • 延迟滑块       │                    │  │ • L/R 分离  │  │   │
│  │ • 音量控制       │                    │  │ • 分频器    │  │   │
│  │ • 声道路由       │                    │  │ • 延迟缓冲  │  │   │
│  │ • 测试音         │                    │  └────────────┘  │   │
│  └─────────────────┘                    └────────┬─────────┘   │
│                                                   │              │
│                              ┌────────────────────┼──────────┐  │
│                              │                    │          │  │
│                         ┌────▼────┐          ┌────▼────┐    │  │
│                         │ BT 音箱A │          │ BT 音箱B │    │  │
│                         │ L声道    │          │ R声道    │    │  │
│                         │ +200ms  │          │ +150ms  │    │  │
│                         └─────────┘          └─────────┘    │  │
│                                                              │  │
│  ┌─────────────────────────────────────────────────────────┐ │  │
│  │              HAL AudioServerPlugin (C)                   │ │  │
│  │              虚拟设备 "Multi-BT Speaker"                  │ │  │
│  │              拦截系统所有音频输出                           │ │  │
│  └─────────────────────────────────────────────────────────┘ │  │
└─────────────────────────────────────────────────────────────────┘
```

### 3.2 音频处理管道

```
系统音频 (来自任意 App)
    │
    ▼
HAL Driver WriteMix 回调
    │  • 捕获 Float32 interleaved stereo
    │  • 写入 POSIX SHM ring buffer
    │
    ▼
SHM Ring Buffer (lock-free SPSC)
    │  • 16384 samples = ~170ms @48kHz
    │  • 无锁，RT-safe
    │
    ▼
Helper IOProc (per-device)
    │
    ├─► [Step 1: 声道分离]
    │    输入: stereo interleaved [L,R,L,R,...]
    │    输出: 根据路由设置，选择 L/R/Both 声道
    │    例: 音箱A = 左声道, 音箱B = 右声道
    │
    ├─► [Step 2: 频段分离]
    │    输入: 声道分离后的音频
    │    低通滤波器 (FIR): 提取 <200Hz 低频 → 低音炮
    │    高通滤波器 (FIR): 提取 >200Hz 中高频 → 主音箱
    │    使用 Accelerate vDSP (SIMD 加速)
    │
    ├─► [Step 3: 延迟缓冲]
    │    输入: 处理后的音频
    │    circular delay buffer (嵌入式数组, RT-safe)
    │    comp_samples 从 config socket 读取 (用户设置的 ms 值)
    │    平滑过渡: crossfade 当延迟值改变时
    │
    ├─► [Step 4: 音量控制]
    │    per-device volume (Q16 格式)
    │    从 config socket 读取
    │
    ▼
物理蓝牙设备输出
```

### 3.3 延迟缓冲设计（核心改进）

**问题回顾：** AudioRouterNow 的延迟缓冲被 revert 的三个原因：
1. 固定值不适用 → **改为用户可调滑块**
2. 热插拔突变 → **改为 crossfade 平滑过渡**
3. 零初始化杂音 → **改为预填充静音**

**改进的延迟缓冲数据结构：**

```c
typedef struct DeviceOutput {
    // ... 现有字段 (AudioRouterNowHelper.c:285-338) ...
    
    /* ── Per-Device Delay Compensation ── */
    bool             is_bluetooth;         /* 自动检测 transport type */
    _Atomic uint32_t delay_ms;             /* 用户设置的延迟 (ms) */
    _Atomic uint32_t comp_samples;         /* delay_ms 转换为 stereo samples */
    _Atomic uint32_t delay_target_samples; /* 新目标值, crossfade 用 */
    uint32_t         delay_write_pos;      /* IOProc 私有 */
    float            delay_buf[DELAY_BUF_SAMPLES];  /* 嵌入式 circular buffer */
    
    /* Crossfade 状态 (IOProc 私有) */
    uint32_t         crossfade_remaining;  /* crossfade 剩余 samples */
    uint32_t         crossfade_total;      /* crossfade 总 samples */
} DeviceOutput;
```

**延迟值改变时的处理（crossfade）：**
```
旧延迟: comp_samples = 9600 (200ms @48kHz)
新延迟: comp_samples = 7200 (150ms @48kHz)

Crossfade 过程 (约 10ms = 480 samples):
  Frame N:     old_weight=1.0, new_weight=0.0  → 完全用旧延迟
  Frame N+240: old_weight=0.5, new_weight=0.5  → 混合
  Frame N+480: old_weight=0.0, new_weight=1.0  → 完全用新延迟
```

### 3.4 Config Socket 协议扩展

**现有协议（JSON Lines，AudioRouterNowHelper.c:2413-2475）：**
```json
// 添加输出设备
{"cmd":"set_outputs", "token":"...", "outputs":[{"uid":"xxx","ch_offset":0}]}
// 查询状态
{"cmd":"status"}
// 设置音量
{"cmd":"set_volume", "token":"...", "uid":"xxx", "volume":0.8}
```

**新增命令：**
```json
// 设置单个设备的延迟 (ms)
{"cmd":"set_delay", "token":"...", "uid":"xxx", "delay_ms":200}

// 设置声道路由
{"cmd":"set_channel_route", "token":"...", "uid":"xxx", "route":"left"}
// route: "stereo" | "left" | "right" | "mono"

// 设置频段分离
{"cmd":"set_crossover", "token":"...", "uid":"xxx", "type":"lowpass", "freq_hz":200}
// type: "full" | "lowpass" | "highpass"

// 播放测试音
{"cmd":"test_tone", "token":"...", "uid":"xxx", "freq_hz":440, "duration_ms":2000}
```

### 3.5 UI 设计

```
┌─────────────────────────────────────────────┐
│  🎵 Multi-BT Speaker                   [⚙] │
├─────────────────────────────────────────────┤
│                                              │
│  输出设备: Multi-BT Speaker (虚拟)           │
│  [设为系统默认]                               │
│                                              │
├─────────────────────────────────────────────┤
│  已连接设备:                                  │
│                                              │
│  ☑ 音箱 A (Living Room)      🔋 85%         │
│    ├─ 音量: ████████░░ 80%                   │
│    ├─ 延迟: ████████░░ 200ms   [🔊 测试]    │
│    └─ 声道: [立体声] [左声道] [右声道]        │
│                                              │
│  ☑ 音箱 B (Bedroom)          🔋 62%         │
│    ├─ 音量: ██████░░░░ 60%                   │
│    ├─ 延迟: ██████░░░░ 150ms   [🔊 测试]    │
│    └─ 声道: [立体声] [左声道] [右声道]        │
│                                              │
│  ☑ 低音炮 (Subwoofer)                       │
│    ├─ 音量: ██████████ 100%                  │
│    ├─ 延迟: ████████░░ 180ms   [🔊 测试]    │
│    └─ 频段: [低通 200Hz]                      │
│                                              │
├─────────────────────────────────────────────┤
│  [▶ 开始共享]  [⏹ 停止]  [🔊 全部测试音]    │
└─────────────────────────────────────────────┘
```

---

## 四、实现计划

### Phase 1：延迟同步（核心功能）

**目标：** 多蓝牙音箱 + 用户可调延迟 + 独立音量

**改动文件和行数估算：**

| 文件 | 改动内容 | 行数 |
|------|---------|------|
| `helper/AudioRouterNowHelper.c` | DeviceOutput 添加延迟字段 | +30 |
| `helper/AudioRouterNowHelper.c` | IOProc 添加延迟缓冲逻辑 | +60 |
| `helper/AudioRouterNowHelper.c` | config socket 添加 set_delay 命令 | +40 |
| `helper/AudioRouterNowHelper.c` | 热插拔时延迟平滑过渡 | +30 |
| `helper/AudioRouterNowHelper.c` | 测试音生成 | +40 |
| `engine/menu_bar_app.py` | 延迟滑块 UI | +80 |
| `engine/device_manager.py` | 延迟配置持久化 | +30 |
| **总计** | | **~310 行** |

**关键实现细节：**

1. **延迟缓冲（嵌入式数组，RT-safe）：**
   - 基于被 revert 的 commit 9d4b177 的实现
   - 改进 1：用户可调而非固定 200ms
   - 改进 2：crossfade 平滑过渡而非突变
   - 改进 3：首次激活时预填充静音

2. **延迟值持久化：**
   - 保存在 `~/.audiorouter/devices.json`
   - 按设备 UID 索引

3. **测试音：**
   - 440Hz 正弦波，2 秒
   - 每个设备独立播放
   - 用于用户校准延迟

**验收标准：**
- [ ] 两个蓝牙音箱同时播放同一音频
- [ ] 每个音箱的延迟可独立调节（0-500ms）
- [ ] 延迟值改变时无爆音（crossfade）
- [ ] 热插拔设备时延迟设置保持
- [ ] 音量可独立控制
- [ ] 配置在重启后保持

---

### Phase 2：声道分离

**目标：** 左/右声道分别送到不同音箱

| 文件 | 改动内容 | 行数 |
|------|---------|------|
| `helper/AudioRouterNowHelper.c` | IOProc 添加声道路由逻辑 | +40 |
| `helper/AudioRouterNowHelper.c` | config socket 添加 set_channel_route | +30 |
| `engine/menu_bar_app.py` | 声道选择 UI | +30 |
| **总计** | | **~100 行** |

**声道路由选项：**
- `stereo`：原始立体声（默认）
- `left`：只播放左声道（两个声道都输出 L）
- `right`：只播放右声道（两个声道都输出 R）
- `mono`：左右声道混合为单声道

**验收标准：**
- [ ] 音箱 A 只播放左声道，音箱 B 只播放右声道
- [ ] 声道切换无爆音
- [ ] 可以随时切换回立体声

---

### Phase 3：频段分离（低音炮模式）

**目标：** 低频送到专门的低音音箱

| 文件 | 改动内容 | 行数 |
|------|---------|------|
| `helper/AudioRouterNowHelper.c` | FIR 滤波器实现 (vDSP) | +80 |
| `helper/AudioRouterNowHelper.c` | config socket 添加 set_crossover | +30 |
| `engine/menu_bar_app.py` | 频段选择 UI | +20 |
| **总计** | | **~130 行** |

**滤波器设计：**
- 使用 Accelerate vDSP 的 FIR 滤波器
- 低通滤波器：提取 < crossover_freq 的低频
- 高通滤波器：提取 >= crossover_freq 的中高频
- 默认 crossover: 200Hz

**验收标准：**
- [ ] 低音炮只播放低频（<200Hz）
- [ ] 主音箱只播放中高频（>=200Hz）
- [ ] crossover 频率可调

---

### Phase 4：完善和优化

| 内容 | 行数 |
|------|------|
| 测试音校准流程 | +40 |
| 预设系统（保存/加载） | +60 |
| 启动时自动连接已知设备 | +30 |
| 电池电量显示 | +20 |
| **总计** | **~150 行** |

---

## 五、关键技术决策

### 5.1 为什么选择 AudioRouterNow 而非 PairPods

| 维度 | AudioRouterNow | PairPods |
|------|---------------|----------|
| 架构 | HAL Driver + Helper (可加 DSP) | Aggregate Device (不可加 delay) |
| 延迟支持 | 已有框架，只需改进 | 需要重写整个音频管道 |
| 代码量 | ~5000 行 C + Python | ~2400 行 Swift |
| 改动量 | ~310 行 (Phase 1) | ~2000+ 行 (重写) |
| 协议 | GPL-3.0 | MIT |

### 5.2 为什么用嵌入式数组而非 heap 分配

```c
// ✅ 正确：嵌入式数组
float delay_buf[DELAY_BUF_SAMPLES];

// ❌ 错误：heap 分配
float *delay_buf = malloc(...);
```

**原因：**
1. **RT-safe**：IOProc 中不能调用 malloc/free
2. **无泄漏**：memset(&dev, 0, ...) 自动清零
3. **无 NULL 检查**：不需要在 IOProc 中检查指针
4. **缓存友好**：数据和结构体在同一内存区域

### 5.3 为什么用 atomic 而非 mutex

**原因：**
1. **RT-safe**：mutex 可能导致优先级反转
2. **无阻塞**：atomic 操作永远不阻塞
3. **低延迟**：atomic load/store 是单条 CPU 指令

### 5.4 crossfade 平滑过渡

当延迟值改变时，不是突变（会产生爆音），而是 crossfade：
- 约 10ms 的过渡窗口（480 samples @48kHz）
- 旧延迟的输出线性衰减
- 新延迟的输出线性增强
- 两者混合，无感知切换

---

## 六、风险和缓解

| 风险 | 概率 | 影响 | 缓解措施 |
|------|------|------|---------|
| HAL Driver 在 macOS 13 上不兼容 | 中 | 高 | 测试 macOS 13，必要时调整 API |
| 蓝牙延迟漂移导致同步失效 | 中 | 中 | crossfade 平滑过渡，定期重新校准 |
| 多设备同时输出导致 CPU 过载 | 低 | 中 | 限制最大设备数（8个） |
| config socket 通信延迟 | 低 | 低 | Unix Domain Socket，延迟 <1ms |

---

## 七、开发环境

### 7.1 依赖

- macOS 13+ (Ventura)
- Xcode 14+ (Command Line Tools)
- Python 3.9+
- CoreAudio Framework
- Accelerate Framework (vDSP)

### 7.2 构建

```bash
# Helper
cd helper && make

# Driver
cd driver && make

# 安装 Driver
sudo cp -R AudioRouterNow.driver /Library/Audio/Plug-Ins/HAL/

# 启动 Helper
./AudioRouterNowHelper

# 启动 UI
python3 -m engine.menu_bar_app
```

### 7.3 测试

```bash
# 单元测试
cd tests && python3 -m pytest

# 集成测试
# 1. 连接两个蓝牙音箱
# 2. 启动 Multi-BT Speaker
# 3. 播放音乐
# 4. 调节延迟滑块
# 5. 验证同步

# 压力测试
# 1. 连接 4+ 蓝牙设备
# 2. 持续播放 1 小时
# 3. 监控 CPU 和内存
```

---

## 八、里程碑

| 里程碑 | 目标 | 预计时间 |
|--------|------|---------|
| M1 | Phase 1 完成：延迟同步 + 独立音量 | 2 周 |
| M2 | Phase 2 完成：声道分离 | 1 周 |
| M3 | Phase 3 完成：频段分离 | 1 周 |
| M4 | Phase 4 完成：测试音 + 预设 | 1 周 |
| M5 | 测试和优化 | 1 周 |

**总计：约 6 周**

---

## 九、配置文件格式

**~/.audiorouter/devices.json**
```json
{
  "devices": {
    "XX-XX-XX-XX-XX-XX:output": {
      "name": "音箱 A",
      "delay_ms": 200,
      "volume": 0.8,
      "channel_route": "left",
      "crossover": "full"
    },
    "YY-YY-YY-YY-YY-YY:output": {
      "name": "音箱 B",
      "delay_ms": 150,
      "volume": 0.6,
      "channel_route": "right",
      "crossover": "full"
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

---

## 十、术语表

| 术语 | 说明 |
|------|------|
| HAL | Hardware Abstraction Layer，硬件抽象层 |
| AudioServerPlugin | macOS 虚拟音频设备插件，无需 kext |
| IOProc | CoreAudio 的音频回调函数 |
| SPSC | Single Producer Single Consumer，单生产者单消费者 |
| SHM | Shared Memory，共享内存 |
| SRC | Sample Rate Conversion，采样率转换 |
| FIR | Finite Impulse Response，有限脉冲响应滤波器 |
| vDSP | Apple Accelerate framework 的数字信号处理库 |
| crossfade | 交叉淡入淡出，用于平滑过渡 |
| RT-safe | Real-time safe，实时安全（无锁、无阻塞、无分配） |

---

## 十一、参考资源

- [AudioRouterNow 源码](https://github.com/mauriciomorkun/AudioRouterNow)
- [PairPods 源码](https://github.com/wozniakpawel/PairPods)
- [Apple AudioServerPlugin 文档](https://developer.apple.com/documentation/coreaudio/audioserverplugin)
- [Accelerate vDSP 文档](https://developer.apple.com/documentation/accelerate/vdsp)
- [PipeWire Multi-Output](https://github.com/jeremyoverman/pipewire-multi-output)

---

**文档版本：** 1.0
**最后更新：** 2026-07-17
