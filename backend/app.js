/**
 * 矩侨触觉手套 - 串口解析与 UDP 转发服务 + 触觉热力图 Web 可视化
 * 功能：
 *  1. 以 921600 bps 的高波特率监听指定 COM 口
 *  2. 实现健壮的 Buffer 解析：检测帧头(0xAA 0x55 0x03 0x99)、分包组装
 *  3. 从两个分包中提取 256 字节的完整压力数组
 *  4. 通过 UDP 将数据实时转发至本地 127.0.0.1:8080
 *  5. 通过 WebSocket 实时推送触觉数据给 Web 浏览器（http://localhost:3000）
 *
 * 硬件协议：
 *  - 波特率: 921600 bps
 *  - 帧头: 0xAA 0x55 0x03 0x99 (4字节)
 *  - 第一包: [帧头] + 0x01 + 传感器类型 + 128字节数据
 *  - 第二包: [帧头] + 0x02 + 传感器类型 + 144字节数据 (前128字节为压力数据 + 后16字节陀螺仪)
 */

const express = require('express');
const fs = require('fs');
const { createServer } = require('http');
const { Server: SocketIOServer } = require('socket.io');
const path = require('path');
const { createTactileService } = require('./lib/tactile-service');
const { createRecordingSessionManager } = require('./lib/recording-session-manager');
const { createViveTrackerService } = require('./lib/vive-tracker-service');
const { createManusService } = require('./lib/manus-service');
const { createManusSdkService } = require('./lib/manus-sdk-service');
const { registerRecordingAudioApi } = require('./lib/recording-audio-api');
const { registerReplayApi } = require('./lib/replay-api');
const { loadDefaultConfig, requireConfigValue } = require('./lib/default-config');
const { isDisabledEnvFlag } = require('./lib/env-utils');
const {
  normalizeTrackerRole,
  normalizeRawFedCoreHeadTracker
} = require('./lib/tracker-utils');

const REPO_ROOT = path.resolve(__dirname, '..');
const DEFAULT_CONFIG = loadDefaultConfig(REPO_ROOT);

function requireAudioVolumeIntensity(dottedPath) {
  const rawValue = requireConfigValue(DEFAULT_CONFIG, dottedPath);
  const value = Number(rawValue);

  if (!Number.isFinite(value)) {
    throw new Error(`Invalid audio volume config ${dottedPath}: expected a number from 0 to 10`);
  }

  if (value < 0 || value > 10) {
    throw new Error(`Invalid audio volume config ${dottedPath}: expected 0 <= value <= 10`);
  }

  return value;
}

function requireCollectionMode(dottedPath) {
  const rawValue = requireConfigValue(DEFAULT_CONFIG, dottedPath);
  const normalized = String(rawValue || '').trim().toLowerCase();

  if (normalized === 'direct') {
    return true;
  }
  if (normalized === 'legacy') {
    return false;
  }

  throw new Error(`Invalid config ${dottedPath}: expected "direct" or "legacy"`);
}

const FRONTEND_DEFAULT_CONFIG = {
  directCalibrationPromptMode: requireCollectionMode('collection_mode'),
  frontend: {
    collection: {
      autoTactileCalibrationOnStart: requireConfigValue(
        DEFAULT_CONFIG,
        'frontend.collection.auto_tactile_calibration_on_start'
      )
    },
    audio: {
      volume: {
        startRecording: requireAudioVolumeIntensity('frontend.audio.volume.start_recording'),
        stopRecording: requireAudioVolumeIntensity('frontend.audio.volume.stop_recording'),
        backsound: requireAudioVolumeIntensity('frontend.audio.volume.backsound')
      }
    }
  }
};

// ============= 配置参数 - 支持多个手套 =============
/**
 * 配置多个设备。每个对象代表一个手套（左手、右手等）
 */
const DEVICES = [
  {
    name: '左手',
    serialPort: requireConfigValue(DEFAULT_CONFIG, 'backend.tactile.left.serial_port'),
    udpPort: 8080
  },
  {
    name: '右手',
    serialPort: requireConfigValue(DEFAULT_CONFIG, 'backend.tactile.right.serial_port'),
    udpPort: 8081
  }
  // 如果需要更多设备，继续添加即可
];

const BAUD_RATE = 921600;
const UDP_HOST = '127.0.0.1';
const WEB_SERVER_PORT = 3000;  // Web 服务器端口，访问 http://localhost:3000 查看触觉热力图
const PUBLIC_ROOT = path.join(__dirname, 'public');
const SOURCES_ROOT = path.join(REPO_ROOT, 'sources');
const THREE_VENDOR_ROOT = path.join(__dirname, 'node_modules', 'three');

// ============= 日志级别配置 =============
/**
 * 日志级别：
 *  'info'  - 只显示关键信息（推荐用于生产环境）
 *  'debug' - 显示详细调试信息（开发调试时用）
 */
const LOG_LEVEL = 'info';  // 改为 'debug' 看详细日志

const log = {
  info: (msg) => console.log(`[INFO ] ${msg}`),
  debug: (msg) => { if (LOG_LEVEL === 'debug') console.log(`[DEBUG] ${msg}`); },
  warn: (msg) => console.warn(`[WARN ] ${msg}`),
  error: (msg) => console.error(`[ERROR] ${msg}`)
};

// 硬件协议常量
const MAX_VIDEO_BASE64_LEN = 6 * 1024 * 1024;  // 约 4.5MB 二进制图像上限
const DEFAULT_VIDEO_SOURCE = 'unity-main-camera';
const TACTILE_LEFT_VERSION = process.env.TACTILE_LEFT_VERSION || 'jq-left';
const TACTILE_RIGHT_VERSION = process.env.TACTILE_RIGHT_VERSION || 'jq-right';

// ============= 全局变量 - 为每个设备维护独立状态 =============
let io = null;  // Socket.io 实例，用于 WebSocket 广播
let isShuttingDown = false;
const videoRegistry = createVideoRegistry();
const recordingSessionManager = createRecordingSessionManager({
  repoRoot: REPO_ROOT,
  directCalibrationPromptMode: FRONTEND_DEFAULT_CONFIG.directCalibrationPromptMode,
  tactileConfigs: {
    left: {
      deviceName: DEVICES[0]?.name || '左手',
      version: TACTILE_LEFT_VERSION
    },
    right: {
      deviceName: DEVICES[1]?.name || '右手',
      version: TACTILE_RIGHT_VERSION
    }
  },
  log,
  onStatusChange: (status) => {
    emitToClients('recording:status', status);
  }
});

function emitToClients(eventName, payload) {
  if (io) {
    io.emit(eventName, payload);
  }
}

function createRealtimeBridge({ eventName, updateRecorder }) {
  return (payload) => {
    updateRecorder(payload);
    emitToClients(eventName, payload);
  };
}

function normalizeVivePoseForRecording(data) {
  if (!data || typeof data !== 'object') {
    return null;
  }
  const role = normalizeTrackerRole(data.role);
  if (!role) {
    return null;
  }
  const originalRole = typeof data.role === 'string' ? data.role.trim().toLowerCase() : '';
  return {
    ...data,
    role,
    originalRole: originalRole && originalRole !== role ? originalRole : data.originalRole
  };
}

function broadcastCalibrationStatus() {
  emitToClients('calibration:status', tactileService.getCalibrationStatus());
}

const tactileService = createTactileService({
  devices: DEVICES,
  baudRate: BAUD_RATE,
  udpHost: UDP_HOST,
  log,
  onRecordedPressureFrame: (payload) => recordingSessionManager.appendRawTactileFrame(payload),
  onPressureFrame: (payload) => emitToClients('pressure_update', payload)
});
const manusSdkService = createManusSdkService({
  backendDir: __dirname,
  log
});
// 当 Manus SDK 客户端启用时，让 manus-service 接管 UDP:9000 (向 Unity
// 广播手腕位姿 = Core 应用完 Dashboard offset 之后的位置)，vive-tracker
// 只负责把 raw pose 喂给 Core。两边共用 UDP:9000 会双源打架。
const manusSdkEnabled = !isDisabledEnvFlag(process.env.MANUS_SDK_ENABLED);
const latestRawViveArrivalByRole = new Map();

function rememberRawViveArrival(data) {
  const role = normalizeTrackerRole(data?.role);
  if (!role || !Number.isFinite(data?.arrivalTimestampMs)) {
    return;
  }
  latestRawViveArrivalByRole.set(role, {
    arrivalTimestampMs: data.arrivalTimestampMs
  });
}

function withRawViveArrivalTimestamp(pose) {
  const role = normalizeTrackerRole(pose?.role);
  const rawArrival = role ? latestRawViveArrivalByRole.get(role) : null;
  if (!rawArrival) {
    return pose;
  }
  return {
    ...pose,
    arrivalTimestampMs: rawArrival.arrivalTimestampMs
  };
}

const viveTrackerService = createViveTrackerService({
  backendDir: __dirname,
  log,
  forwardToUnity: !manusSdkEnabled,
  onPoseUpdate: (data) => {
    rememberRawViveArrival(data);

    // raw Vive pose：唯一用途是喂给 C++ 客户端 → Core，让 Core 套
    // Dashboard offset 再算骨骼。不再进 recorder、不再进 WebSocket——
    // 这两个消费者改从 manus-service 的 onWristPose 取"对齐后"版本。
    const pose = normalizeVivePoseForRecording(data);
    if (!pose) {
      return;
    }

    recordingSessionManager.appendRawViveFrame({
      ...pose,
      source: typeof pose.source === 'string' ? pose.source : 'vive_tracker_raw',
      coordinateFrame: 'openxr_stage',
      calibration: 'raw_unaligned',
      pipeline: 'vive_tracker_direct'
    });

    manusSdkService.forwardTrackerPose(pose);

    // chest 暂未接入 Manus SDK，录制时先直接保存 vive-tracker 的原始位姿，
    // 避免它被手腕那条“必须经过 Core 对齐后再落盘”的链路挡掉。
    if (pose.role === 'head' && !manusSdkEnabled) {
      const headPose = {
        ...pose,
        source: 'vive_tracker_raw_fallback',
        coordinateFrame: 'openxr_stage',
        pipeline: 'head_tracker_raw_fallback',
        trackerType: 'head'
      };
      recordingSessionManager.appendCoreTrackerFrame(headPose);
      emitToClients('vive_tracker_pose', headPose);
    }

    // 回退路径：Manus SDK 没启用时，raw Vive 仍然广播出去保留可观测性，
    // 但不再写入 recorder；录制只保存 Core 处理后的 wrist pose。
    if (!manusSdkEnabled && pose.role !== 'head') {
      emitToClients('vive_tracker_pose', pose);
    }
  }
});
const manusService = createManusService({
  log,
  onSkeletonData: createRealtimeBridge({
    eventName: 'manus_skeleton',
    updateRecorder: (data) => recordingSessionManager.appendRawManusFrame(data)
  }),
  onTrackerData: (data) => {
    const tracker = normalizeRawFedCoreHeadTracker(withRawViveArrivalTimestamp(data));
    const normalizedTracker = {
      ...tracker,
      source: typeof tracker?.source === 'string' ? tracker.source : 'manus_core_tracker_stream',
      coordinateFrame: typeof tracker?.coordinateFrame === 'string' ? tracker.coordinateFrame : 'manus_core_unity_world',
      pipeline: typeof tracker?.pipeline === 'string' ? tracker.pipeline : 'manus_tracker_stream'
    };
    recordingSessionManager.appendCoreTrackerFrame(normalizedTracker);
    emitToClients('vive_tracker_pose', normalizedTracker);
  },
  // Core 算出的手腕世界位姿（已应用 Dashboard 对齐 offset）。用它替代
  // raw Vive 驱动 Unity 手腕 + 进 recorder 的 vive_tracker_*.jsonl，
  // 这样录制和 Unity 显示都与 Core 同源。
  onWristPose: createRealtimeBridge({
    eventName: 'vive_tracker_pose',
    updateRecorder: (pose) => {
      const tracker = withRawViveArrivalTimestamp(pose);
      recordingSessionManager.appendCoreTrackerFrame({
        ...tracker,
        coordinateFrame: 'manus_core_unity_world',
        pipeline: 'manus_skeleton_root',
        trackerType: tracker?.role === 'left_wrist' ? 'left_hand' : 'right_hand'
      });
    }
  })
});

function createVideoState(source = 'unknown') {
  return {
    frameCount: 0,
    droppedFrameCount: 0,
    lastFrameId: -1,
    lastCaptureTimestamp: 0,
    lastReceiveTimestamp: 0,
    lastWidth: 0,
    lastHeight: 0,
    lastSource: source
  };
}

function createVideoRegistry() {
  const summaryState = createVideoState();
  const sourceStates = new Map();

  function normalizeSource(source) {
    if (typeof source === 'string' && source.trim().length > 0) {
      return source.trim();
    }
    return 'unknown-source';
  }

  function getSourceState(source) {
    const normalizedSource = normalizeSource(source);

    if (!sourceStates.has(normalizedSource)) {
      sourceStates.set(normalizedSource, createVideoState(normalizedSource));
    }

    return sourceStates.get(normalizedSource);
  }

  function isOutdatedFrame(state, frameId, timestamp) {
    const hasValidFrameId = Number.isFinite(frameId);
    const hasValidTimestamp = Number.isFinite(timestamp);
    const isOutdatedByFrameId = hasValidFrameId && frameId <= state.lastFrameId;
    const isOutdatedByTimestamp = hasValidTimestamp && timestamp <= state.lastCaptureTimestamp;

    return isOutdatedByFrameId && (!hasValidTimestamp || isOutdatedByTimestamp);
  }

  function updateStateFromFrame(state, frame) {
    state.frameCount++;
    state.lastFrameId = Number.isFinite(frame.frameId) ? frame.frameId : (state.lastFrameId + 1);
    state.lastCaptureTimestamp = Number.isFinite(frame.timestamp) ? frame.timestamp : frame.receiveTimestamp;
    state.lastReceiveTimestamp = frame.receiveTimestamp;
    state.lastWidth = Number.isFinite(frame.width) ? frame.width : 0;
    state.lastHeight = Number.isFinite(frame.height) ? frame.height : 0;
    state.lastSource = frame.source;
  }

  function registerFrame(frame) {
    const source = normalizeSource(frame.source || DEFAULT_VIDEO_SOURCE);
    const sourceState = getSourceState(source);
    const normalizedFrame = {
      ...frame,
      source
    };

    if (isOutdatedFrame(sourceState, normalizedFrame.frameId, normalizedFrame.timestamp)) {
      sourceState.droppedFrameCount++;
      summaryState.droppedFrameCount++;
      return { dropped: true, source, sourceState };
    }

    updateStateFromFrame(sourceState, normalizedFrame);
    updateStateFromFrame(summaryState, normalizedFrame);

    return {
      dropped: false,
      source,
      sourceState
    };
  }

  function getStatusSnapshot() {
    const sources = {};
    for (const [source, state] of sourceStates.entries()) {
      sources[source] = {
        ...state,
        streamDelayMs: state.lastReceiveTimestamp - state.lastCaptureTimestamp
      };
    }

    return {
      ...summaryState,
      streamDelayMs: summaryState.lastReceiveTimestamp - summaryState.lastCaptureTimestamp,
      sourceCount: Object.keys(sources).length,
      sources
    };
  }

  return {
    normalizeSource,
    registerFrame,
    getStatusSnapshot
  };
}

function ingestVideoFrame({ source, frameId, timestamp, width, height, receiveTimestamp, format, imageBase64, extraLogText = '' }) {
  const frameResult = videoRegistry.registerFrame({
    source,
    frameId,
    timestamp,
    width,
    height,
    receiveTimestamp
  });

  if (frameResult.dropped) {
    return {
      ok: true,
      dropped: true,
      reason: '旧帧',
      serverTimestamp: receiveTimestamp
    };
  }

  const sourceState = frameResult.sourceState;

  if (sourceState.frameCount % 120 === 0) {
    const delay = sourceState.lastReceiveTimestamp - sourceState.lastCaptureTimestamp;
    const suffix = extraLogText ? `, ${extraLogText}` : '';
    log.info(
      `视频流状态[${source}]: 已接收 ${sourceState.frameCount} 帧, 分辨率 ${sourceState.lastWidth}x${sourceState.lastHeight}, ` +
      `捕获到服务端延迟 ${delay}ms${suffix}`
    );
  }

  emitToClients('video_frame', {
    source,
    frameId: sourceState.lastFrameId,
    timestamp: sourceState.lastCaptureTimestamp,
    serverTimestamp: receiveTimestamp,
    width: sourceState.lastWidth,
    height: sourceState.lastHeight,
    format,
    imageBase64
  });

  return {
    ok: true,
    source,
    frameId: sourceState.lastFrameId,
    serverTimestamp: receiveTimestamp
  };
}

function bindRecordingSocketAction(socket, eventName, action, failLogPrefix) {
  socket.on(eventName, async (...args) => {
    const callback = typeof args[args.length - 1] === 'function' ? args.pop() : null;
    const payload = args.length > 0 ? args[0] : undefined;

    try {
      const status = await action(payload);
      socket.emit('recording:status', status);

      if (callback) {
        callback({ ok: true, status });
      }
    } catch (err) {
      log.error(`${failLogPrefix}: ${err.message}`);
      const status = recordingSessionManager.getStatus();
      socket.emit('recording:status', status);
      socket.emit('recording:error', { message: err.message });

      if (callback) {
        callback({ ok: false, message: err.message, status });
      }
    }
  });
}

// ============= 初始化 Web 服务器和 Socket.io =============
function captureTactileCalibrationForSocket(socket, callback = null, options = {}) {
  if (recordingSessionManager.getStatus().status !== 'idle') {
    const message = '采集中无法执行 Calibration。';
    socket.emit('calibration:error', { message });
    if (callback) {
      callback({ ok: false, message });
    }
    return null;
  }

  const calibrationOptions = options && typeof options === 'object' ? options : {};
  const result = tactileService.captureCalibrationSnapshot(calibrationOptions);

  if (!result.ok) {
    socket.emit('calibration:error', { message: result.error });
    if (callback) {
      callback({ ok: false, message: result.error });
    }
    return null;
  }

  log.info(`Calibration 已应用，时间戳 ${result.appliedAt}`);
  if (result.warning) {
    log.warn(`Calibration 警告: ${result.warning}`);
    if (!calibrationOptions.suppressWarningEvent) {
      socket.emit('calibration:warning', { message: result.warning });
    }
  }
  broadcastCalibrationStatus();

  if (callback) {
    callback({
      ok: true,
      status: result.status,
      warning: result.warning || '',
      appliedAt: result.appliedAt
    });
  }
  return result;
}

function initializeWebServer() {
  const app = express();
  const httpServer = createServer(app);

  io = new SocketIOServer(httpServer, {
    cors: { origin: '*' },
    transports: ['websocket', 'polling']
  });

  // 允许 Unity 通过 HTTP POST 上传视频帧
  app.use(express.json({ limit: '8mb' }));

  app.get('/config/default.js', (_req, res) => {
    res
      .type('application/javascript')
      .send(`window.XGLOVE_DEFAULT_CONFIG=${JSON.stringify(FRONTEND_DEFAULT_CONFIG)};`);
  });

  // 托管静态文件（HTML、CSS、JS）
  app.use('/sources', express.static(SOURCES_ROOT));
  if (fs.existsSync(THREE_VENDOR_ROOT)) {
    app.use('/vendor/three', express.static(THREE_VENDOR_ROOT));
  }
  app.use(express.static(PUBLIC_ROOT));

  registerRecordingAudioApi({
    app,
    recordingSessionManager,
    log
  });
  registerReplayApi({
    app,
    repoRoot: REPO_ROOT,
    log
  });

  // 测试路由
  app.get('/test', (req, res) => {
    res.send('Web server is running!');
  });

  // 多来源视频帧上传接口（当前主要用于 Unity）
  app.post('/api/video-frame', (req, res) => {
    const payload = req.body || {};
    const imageBase64 = payload.imageBase64;

    if (typeof imageBase64 !== 'string' || imageBase64.length === 0) {
      return res.status(400).json({ ok: false, error: 'imageBase64 不能为空' });
    }

    if (imageBase64.length > MAX_VIDEO_BASE64_LEN) {
      return res.status(413).json({ ok: false, error: '视频帧过大，请降低分辨率或 JPG 质量' });
    }

    const frameId = Number.parseInt(payload.frameId, 10);
    const timestamp = Number.parseInt(payload.timestamp, 10);
    const width = Number.parseInt(payload.width, 10);
    const height = Number.parseInt(payload.height, 10);
    const source = videoRegistry.normalizeSource(payload.source || DEFAULT_VIDEO_SOURCE);
    const format = typeof payload.format === 'string' ? payload.format : 'jpeg';
    const receiveTimestamp = Date.now();

    return res.json(ingestVideoFrame({
      source,
      frameId,
      timestamp,
      width,
      height,
      receiveTimestamp,
      format,
      imageBase64
    }));
  });

  // 二进制视频帧上传接口（高性能：直接接收 JPEG 字节，无 base64 开销）
  app.post('/api/video-frame-bin', express.raw({ type: 'image/jpeg', limit: '2mb' }), (req, res) => {
    const jpegBuffer = req.body;
    if (!Buffer.isBuffer(jpegBuffer) || jpegBuffer.length === 0) {
      return res.status(400).json({ ok: false, error: 'JPEG body 不能为空' });
    }

    const frameId = Number.parseInt(req.headers['x-frame-id'], 10) || 0;
    const timestamp = Number.parseInt(req.headers['x-timestamp'], 10) || Date.now();
    const width = Number.parseInt(req.headers['x-width'], 10) || 0;
    const height = Number.parseInt(req.headers['x-height'], 10) || 0;
    const source = videoRegistry.normalizeSource(req.headers['x-source'] || DEFAULT_VIDEO_SOURCE);
    const receiveTimestamp = Date.now();
    const imageBase64 = jpegBuffer.toString('base64');

    return res.json(ingestVideoFrame({
      source,
      frameId,
      timestamp,
      width,
      height,
      receiveTimestamp,
      format: 'jpeg',
      imageBase64,
      extraLogText: `JPEG ${(jpegBuffer.length / 1024).toFixed(1)}KB`
    }));
  });

  // 调试接口：查看视频流状态
  app.get('/api/video-status', (req, res) => {
    res.json({
      ok: true,
      ...videoRegistry.getStatusSnapshot()
    });
  });

  // WebSocket 连接事件处理
  io.on('connection', (socket) => {
    log.info(`Web 客户端已连接 (${socket.id})`);

    // 新连接立刻下发视频状态，便于前端显示
    socket.emit('video_status', {
      ...videoRegistry.getStatusSnapshot()
    });
    socket.emit('recording:status', recordingSessionManager.getStatus());
    socket.emit('calibration:status', tactileService.getCalibrationStatus());

    bindRecordingSocketAction(
      socket,
      'recording:start',
      (payload) => recordingSessionManager.start(payload || {}),
      '启动录制失败'
    );
    bindRecordingSocketAction(socket, 'recording:stop', () => recordingSessionManager.stop(), '停止录制失败');
    bindRecordingSocketAction(
      socket,
      'recording:fail-last',
      (payload) => {
        const failReasonCode = payload?.failReasonCode === 'other_failed'
          ? 'other_failed'
          : 'operation_failed';
        return recordingSessionManager.failLastCompletedSession({
          failReasonCode,
          failReason: failReasonCode === 'other_failed'
            ? 'operator clicked 其他fail'
            : 'operator clicked 操作fail'
        });
      },
      '标记上一条录制 failed 失败'
    );

    socket.on('calibration:capture', (...args) => {
      const callback = typeof args[args.length - 1] === 'function' ? args[args.length - 1] : null;
      const payload = args.find((arg) => arg && typeof arg === 'object' && typeof arg !== 'function') || {};
      captureTactileCalibrationForSocket(socket, callback, payload);
    });

    socket.on('disconnect', () => {
      log.info(`Web 客户端已断开 (${socket.id})`);
    });
  });

  // 启动 HTTP 服务器
  httpServer.listen(WEB_SERVER_PORT, '127.0.0.1', () => {
    log.info(`Web server listening: http://localhost:${WEB_SERVER_PORT}`);
    log.info(`Replay page: http://localhost:${WEB_SERVER_PORT}/replay.html`);
  });

  httpServer.on('error', (err) => {
    log.error(`Web 服务器错误: ${err.message}`);
  });
}

// ============= 主程序入口 =============
function formatEnabled(value) {
  return value ? 'enabled' : 'disabled';
}

function printStartupSummary() {
  const manusUserId = process.env.MANUS_USER_ID || '0';
  console.log('');
  console.log('============================================================');
  console.log(' Multimodal Data Collection Backend');
  console.log('============================================================');
  console.log(` Web UI            http://localhost:${WEB_SERVER_PORT}`);
  console.log(` Log level         ${LOG_LEVEL}`);
  console.log(` Tactile devices   ${DEVICES.length}`);
  DEVICES.forEach((device, index) => {
    const label = index === 0 ? 'left tactile' : index === 1 ? 'right tactile' : `tactile ${index + 1}`;
    console.log(`  - ${label}: ${device.serialPort} -> UDP ${UDP_HOST}:${device.udpPort}`);
  });
  console.log(` VIVE trackers     ${formatEnabled(process.env.VIVE_ENABLED !== '0')}`);
  console.log(` MANUS SDK         ${formatEnabled(manusSdkEnabled)} (userId=${manusUserId})`);
  console.log(` Recording         left=${TACTILE_LEFT_VERSION}, right=${TACTILE_RIGHT_VERSION}`);
  console.log('============================================================');
  console.log('');
}

async function main() {
  printStartupSummary();

  if (FRONTEND_DEFAULT_CONFIG.directCalibrationPromptMode) {
    await recordingSessionManager.prepareWorkspace();
  }

  initializeWebServer();
  tactileService.initializeUDP();
  tactileService.initializeSerial();
  viveTrackerService.start();
  manusService.start();
  manusSdkService.start();

  console.log('Press Ctrl+C to stop.\n');

  async function shutdownAndExit(showSignalTip = false) {
    if (isShuttingDown) {
      return;
    }
    isShuttingDown = true;

    if (showSignalTip) {
      console.log('\nShutdown requested, stopping services...');
      console.log('\n收到中断信号，正在关闭...');
    }

    viveTrackerService.stop();
    manusService.stop();
    manusSdkService.stop();
    tactileService.stop();
    try {
      await recordingSessionManager.stop();
    } catch (err) {
      log.warn(`关闭录制会话时出错: ${err.message}`);
    }

    setTimeout(() => process.exit(0), 100);
  }

  // 优雅关闭
  process.on('SIGINT', () => { void shutdownAndExit(true); });
  process.on('SIGTERM', () => { void shutdownAndExit(false); });
}

// 启动
main().catch((err) => {
  log.error(`Startup failed: ${err.message}`);
  process.exit(1);
});
