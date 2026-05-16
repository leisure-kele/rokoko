# Manus SDK Client (standalone, C++ 或 Python)

独立的 Manus 数据采集客户端，不依赖 Unity：

- 直接通过 **Manus Core SDK v3.1.1** 订阅 Raw Skeleton 流；
- 以 **世界坐标系** 获取掌心位姿 + 手指关节变换（无需客户端再做坐标变换）；
- 把每帧骨骼 JSON 通过 **UDP → 127.0.0.1:9001** 发给 Node 后端（`backend/lib/manus-service.js`）；
- 同时在 **UDP:9002** 监听来自 `vive-tracker-service.js` 转发的 Vive Tracker 位姿，
  调用 `CoreSdk_SendDataForTrackers` 把 Tracker 喂给 Core，Core 会自动把它用作骨架根节点的世界位姿——**实现 tracker-to-glove 变换**。

> 数据包格式与 Unity `ManusDataExporter.cs` 完全一致，`manus-service.js` 无需改动即可消费。

## 两种实现，功能等价

| 实现 | 文件 | 需要编译器? | 何时用 |
|------|------|-------------|--------|
| **Python（默认，推荐）** | `manus_sdk_client.py` | ❌ 不需要 | 不想装 VS / 快速上手 |
| **C++（可选）** | `ManusSdkClient.cpp` (+ `.exe`) | ✅ 需要 VS 2022 Build Tools | 追求更低延迟，或已有编译环境 |

后端 `manus-sdk-service.js` 自动选择：如果 `bin\Release\ManusSdkClient.exe` 存在则用 C++，否则用 Python。可通过 `MANUS_SDK_BACKEND=python` / `MANUS_SDK_BACKEND=exe` 强制指定。

### Python 客户端（零编译）

**依赖**：
- Windows 10/11 x64
- Python 3.8+（ctypes 是标准库，无需安装任何第三方包）
- Manus Core 已安装并运行（`Local` 模式）
- `ManusSDK.dll` 可被找到（默认从 `ManusSDK_v3.1.1/SDKMinimalClient_Windows/ManusSDK/lib/` 加载，或设 `MANUS_SDK_DLL` 覆盖）

**运行**（由后端自动拉起）：直接 `backend\run.bat` 或 `set MANUS_SDK_ENABLED=1 && npm start`。

**手动调试**：
```bat
cd scripts\manus_sdk_client
python manus_sdk_client.py
```

**局限性 vs C++**：
- 不解析 `Landscape` stream 来自动挑选 Dashboard 对齐的 userId（因为 `Landscape` struct ~10KB、嵌套层很深，翻译成 `ctypes` 成本高）。默认用 `userId=0`，单用户 Manus Core 通常就是 0，够用。
- 如果 Dashboard tracker-to-wrist offset 没被应用，设 `MANUS_USER_ID=<正确的用户 id>` 强制覆盖。

### C++ 客户端（可选）

**额外依赖**：
- Visual Studio 2022（或 2019），勾选 **Desktop development with C++** 工作负载
- 或只装更轻的 **Build Tools for Visual Studio 2022**

**SDK 路径**：默认 `D:\SSR\multimodel_data_collection\ManusSDK_v3.1.1\SDKMinimalClient_Windows\ManusSDK`，可通过环境变量 `ManusSdkRoot` 覆盖。

**构建**：
```bat
cd scripts\manus_sdk_client
build.bat
```

输出：
```
scripts\manus_sdk_client\bin\Release\ManusSdkClient.exe
scripts\manus_sdk_client\bin\Release\ManusSDK.dll   (PostBuildEvent 自动拷贝)
```

Debug 构建：`build.bat Debug`

## 运行

### 方式 1：由后端自动启动（推荐）

在项目根目录：

```bash
set MANUS_SDK_ENABLED=1
cd backend
npm start
```

启动时会：

1. 触发 `manus-sdk-service.js` 拉起 `ManusSdkClient.exe`；
2. 由 C++ 端连接 Manus Core（本地）；
3. 骨骼数据以 UDP JSON 发给 `manus-service.js`；
4. `viveTrackerService` 收到 Tracker 数据时，额外转发给 `ManusSdkClient.exe`，喂给 Core。

### 方式 2：手动运行（调试用）

```bat
cd scripts\manus_sdk_client\bin\Release
set MANUS_OUT_PORT=9001
set MANUS_TRACKER_IN_PORT=9002
set MANUS_SEND_RATE=60
ManusSdkClient.exe
```

## 环境变量

| 变量名                  | 默认         | 说明                                           |
| ----------------------- | ------------ | ---------------------------------------------- |
| `MANUS_SDK_ENABLED`     | `0`          | 后端是否自动启动本客户端（`1` 开启）           |
| `MANUS_SDK_BACKEND`     | `auto`       | `python` / `exe` 强制选择；`auto` 按 exe 是否存在自动挑 |
| `MANUS_SDK_EXE`         | 默认构建路径 | 覆盖 exe 位置                                  |
| `MANUS_SDK_PY`          | 默认脚本路径 | 覆盖 Python 脚本位置                           |
| `MANUS_PYTHON`          | 自动检测     | 指定运行 Python 客户端的解释器                 |
| `MANUS_SDK_DLL`         | 自动检测     | （Python 客户端）覆盖 `ManusSDK.dll` 路径      |
| `MANUS_USER_ID`         | `0`          | （Python 客户端）tracker 喂入时使用的 userId   |
| `MANUS_CONNECTION_MODE` | `local`      | `local` / `remote` / `integrated`              |
| `MANUS_OUT_PORT`        | `9001`       | 骨骼 JSON 发送到的端口（要与后端监听端口一致） |
| `MANUS_TRACKER_IN_PORT` | `9002`       | Vive Tracker 数据喂入端口                      |
| `MANUS_SEND_RATE`       | `60`         | 发送频率 Hz                                    |
| `MANUS_TRACKER_FEED`    | `1`          | `0` 关闭 Tracker 喂入功能                      |

## tracker-to-glove transform 的工作方式

1. `scripts/vive_tracker_reader.py` 读取 OpenVR 数据；
2. `backend/lib/vive-tracker-service.js` 把每条 pose 广播到内部总线；
3. `app.js` 的 `onPoseUpdate` 中同步 `manusSdkService.forwardTrackerPose(data)` 经 UDP:9002 转发；
4. C++ 客户端 `RunTrackerListener` 收到后解析成 `TrackerData`：
   - `trackerId = "vive_<role>"`（仅做标识）
   - `trackerType = TrackerType_LeftHand / RightHand`（由 `role` 映射而来，Core **就是靠这个字段去匹配 Dashboard 里对齐好的 `TrackerOffsetType_LeftHandTrackerToWrist` / `RightHandTrackerToWrist`**，千万不能填 `TrackerType_Unknown`）
   - `userId` 从 Landscape 回调里取：优先挑选 profile 中已经写入手腕 offset 的那个用户，也就是你在 Dashboard 上做对齐的那个用户。
5. 调用 `CoreSdk_SendDataForTrackers`。Core 拿到 `trackerType + userId` 就会自动套用 Dashboard 保存的 translation/rotation offset，手掌根节点从 Tracker 物理位置换算到真实的手腕位置；
6. Raw Skeleton Stream 在 `HandMotion_Auto` 下用上述校准后的根节点继续算骨骼，世界坐标直接出，客户端拿到的 `pos/rot` 无需再乘矩阵。

> **Dashboard 对齐的数据流向**：对齐仅写入当前 user 的 `UserProfileLandscapeData.trackerOffsets[]`。SDK 不导出 `CoreSdk_GetTrackerOffset`，所以我们通过 **Landscape 回调** 读取到这份 profile、拿到正确的 `userId`，并保证 `trackerType` 对上号——Core 自然就会把 offset 应用上去。
>
> 如果启动日志里没看到 `Manus user id for tracker forwarding: N (has Dashboard tracker-to-wrist offset)`，说明 Core 侧没找到已对齐的用户，此时发过去的 Vive 数据不会被套上偏移。请在 Manus Dashboard 里重新完成对齐流程。

## 输出 JSON 协议

```json
{
  "type": "manus_skeleton",
  "hand": "left",
  "source": "manus_sdk",
  "gloveId": 12345,
  "timestamp": 1713200000123,
  "bones": [
    { "name": "l_hand",            "pos": [x,y,z], "rot": [x,y,z,w] },
    { "name": "l_thumb_metacarpal","pos": [x,y,z], "rot": [x,y,z,w] },
    { "name": "l_thumb_proximal",  "pos": [x,y,z], "rot": [x,y,z,w] },
    ...
  ]
}
```

骨骼命名规则：`{side}_{chain}[_{finger_joint}]`，例如：

- `l_hand` / `r_hand`
- `l_thumb_metacarpal` / `l_thumb_proximal` / `l_thumb_tip`
- `r_index_metacarpal` / `r_index_proximal` / `r_index_intermediate` / `r_index_distal` / `r_index_tip`

## 与 Unity 方案的关系

`ManusDataExporter.cs`（Unity）和本客户端输出格式兼容，都能被 `manus-service.js` 消费。二选一：

- **Unity 在运行** → 保留原 `MANUS_SDK_ENABLED=0`，让 Unity 负责骨骼转发；
- **无 Unity、纯数据采集** → 设 `MANUS_SDK_ENABLED=1`，后端自动拉起本客户端。
