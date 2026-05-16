# X-Glove 多模态数据采集系统

面向灵巧操作研究的多模态数据采集与离线对齐工具链。支持同步采集矩侨触觉手套的压力数据、Manus 手部骨骼、MANUS Core Tracker 位姿、Vive Tracker 原始位姿、浏览器麦克风音频，以及可选的 DJI 视频；采集完成后通过离线流水线对齐到统一时间轴，生成可回放和训练友好的数据集。

## 目录结构

```text
X-Glove/
├── backend/                       # Node.js 后端 + Web 采集页 + 回放页
│   ├── app.js                     # 主服务：串口解析、UDP、Socket.IO、服务编排
│   ├── lib/                       # 各子服务模块（触觉 / Manus / Vive / 录制 / 回放）
│   ├── public/                    # 前端实时采集与回放页面
│   └── package.json
│
├── offline_align/                 # 离线对齐流水线（step01 ~ step05）
│   ├── offline_align.py           # 流水线入口
│   └── offline_step0X_*.py        # 分类 / 音频对齐 / 主时间轴 / 重采样 / MCAP→MP4
│
├── scripts/                       # 设备桥接与资源生成脚本
│   ├── vive_tracker_reader.py     # OpenXR Vive Tracker 读取（JSON Lines）
│   ├── generate_backsound.py      # 生成 collector 校准提示音
│   └── manus_sdk_client/          # 独立 MANUS SDK 客户端（Python / C++ 两种实现）
│
├── sources/                       # 校准提示音资源（backsound_profiles.json + collector_01..08）
├── tools/                         # 辅助工具
├── requirements.txt               # Python 依赖
├── LICENSE
└── README.md
```

## 先决条件

| 组件 | 说明 |
| --- | --- |
| Windows 10/11 x64 | 主要测试平台 |
| Node.js | `>=14`，LTS 版本均可 |
| Python | 推荐 3.10，3.8+ 可用 |
| MANUS Core | v3.1.1，本地运行 |
| Manus SDK | 需将官方 SDK 解压到项目根的 `ManusSDK_v3.1.1/` |
| SteamVR / OpenXR | Vive Tracker 读取必需 |
| FFmpeg / FFprobe | DJI 音频对齐与 MP4 导出必需 |

推荐通过 conda 安装 FFmpeg：

```bash
conda install -c conda-forge ffmpeg
```

## 安装

```bash
# 项目根目录
pip install -r requirements.txt

# 后端依赖
cd backend
npm install
```

Manus SDK 厂商包需另外下载，解压到仓库根目录的 `ManusSDK_v3.1.1/`（默认被 `.gitignore` 忽略）。

## 启动后端

```bash
cd backend
npm start
```

- 实时采集页：<http://localhost:3000>
- 数据回放页：<http://localhost:3000/replay.html>

后端启动后自动：监听触觉串口、拉起 Vive Tracker 读取子进程、启动 MANUS SDK 客户端、注册录制与回放 API。

## 运行时关键配置

手套串口号在 [config/default.yaml](config/default.yaml) 中修改：

```yaml
backend:
  tactile:
    left:
      serial_port: COM7
    right:
      serial_port: COM13
```

常用环境变量：

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `MANUS_SDK_ENABLED` | 非 `0` 即启用 | 启动独立 MANUS SDK 客户端 |
| `MANUS_SDK_BACKEND` | auto | 强制使用 `python` 或 `exe` 版本 |
| `MANUS_USER_ID` | `0` | MANUS Core 用户 ID |
| `MANUS_UDP_PORT` | `9001` | Manus 骨骼 / Tracker 数据端口 |
| `MANUS_TRACKER_IN_PORT` | `9002` | 回灌给 Manus 的 Vive Tracker 端口 |
| `VIVE_ENABLED` | `1` | 启用 Vive Tracker 子进程 |
| `VIVE_RATE` | `120` | Vive Tracker 输出频率 (Hz) |
| `VIVE_PYTHON` / `PYTHON` | auto | 辅助脚本使用的 Python 解释器 |
| `FFMPEG_PATH` | `ffmpeg` | FFmpeg 可执行路径 |
| `FFPROBE_PATH` | `ffprobe` | FFprobe 可执行路径 |
| `TACTILE_LEFT_VERSION` | `jq-left` | 左手触觉版本标签（写入元数据） |
| `TACTILE_RIGHT_VERSION` | `jq-right` | 右手触觉版本标签 |

## 校准音频生成

为了多位数采员能在同一环境中数采，按照如下方式生成供至多8人使用的音频：

```bash
python scripts/generate_backsound.py --mode optimize --count 8 --quality high
```

该命令会写 `sources/backsound_profiles.json` 以及 `sources/backsound/collector_01.mp3` 到 `collector_08.mp3`。
每位数采员使用其中一条，通过webui来区分，例如：

```text
http://localhost:3000/?collector=07
```

## 录制输出

原始会话写入 `offline_align/data_raw/`：

```text
offline_align/data_raw/data_raw_YYYYMMDD_HHMMSS_mmm/
├── tactile_raw/
│   ├── left.jsonl
│   └── right.jsonl
├── manus_raw/
│   └── manus_raw.jsonl
├── vive_raw/
│   └── vive_raw.jsonl
├── core_tracker/
│   └── core_tracker.jsonl
├── sound_capture/
│   ├── microphone_capture.*
│   └── capture_meta.json
└── dji_video/          # 当 step01 导入 DJI 视频时创建
```

约定：
- `vive_raw/vive_raw.jsonl` 为 OpenXR 原始流；
- `core_tracker/core_tracker.jsonl` 为 MANUS Core Tracker 主跟踪流；
- `manus_raw/manus_raw.jsonl` 为 Manus 原始骨骼流；
- 回放时推荐使用离线流水线产出的 `vive_tracker_manus.jsonl`，而非 Vive 原始流。

## 离线对齐

在仓库根目录运行：

```bash
python offline_align/offline_align.py
```

DJI 视频输入布局：

```text
offline_align/dji_raw/
├── h_raw/   # 头部相机
├── l_raw/   # 左手腕相机
└── r_raw/   # 右手腕相机
```

可选参数：

```bash
# 仅处理部分 DJI 角色
python offline_align/offline_align.py --dji-roles head,left,right
python offline_align/offline_align.py --dji-roles none

# 手动指定 FFmpeg 路径
python offline_align/offline_align.py --ffmpeg-path C:\ffmpeg\bin\ffmpeg.exe --ffprobe-path C:\ffmpeg\bin\ffprobe.exe
```

处理后会话输出到 `data/data_XXX/`：

```text
data/data_XXX/
└── raw/
    ├── tactile/
    │   ├── left_hand/left_raw.hdf5
    │   └── right_hand/right_raw.hdf5
    ├── tracking/
    │   ├── manus_skeleton_raw.jsonl
    │   └── vive_tracker_manus.jsonl
    ├── time_sync/
    │   ├── sync_master_timeline_60Hz.csv
    │   └── info.jsonl
    └── ego_dji/
        ├── ego_camera_head/dji_head.mcap
        ├── ego_camera_left/dji_left.mcap
        └── ego_camera_right/dji_right.mcap
```

## 回放

打开 <http://localhost:3000/replay.html>。回放 API 同时识别原始会话（`offline_align/data_raw/data_raw_*`）和处理后会话（`data/data_*`）。手部重建面板使用 Manus 原始骨骼叠加 MANUS Core Tracker 位置，各视图可全屏放大查看。

