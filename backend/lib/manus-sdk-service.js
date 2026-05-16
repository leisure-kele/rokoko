/**
 * 独立 MANUS SDK 客户端子进程管理
 *
 * 拉起 scripts/manus_sdk_client（Python 或 C++ 实现）作为子进程，
 * 通过官方 SDK 从 Manus Core 读取骨骼数据，以 JSON/UDP 形式
 * 发送到 9001 端口（格式与 manus-service.js 消费的完全一致）。
 *
 * 同时把 vive-tracker-service.js 给的 Vive Tracker 位姿回灌到
 * SDK 客户端，驱动 Manus Core 的 tracker-to-glove 变换，让骨骼流
 * 里的手腕世界位姿由 Vive Tracker 主导。
 *
 * 设置 MANUS_SDK_ENABLED=0 可禁用（比如改由 Unity 驱动）。
 * 默认优先选用 Python 版客户端（直接加载 ManusSDK.dll，
 * 当前唯一持有 TrackerStream 录制能力）；设置
 * MANUS_SDK_BACKEND=exe/cpp 才会切到 C++ 二进制。
 */
const { spawn } = require('child_process');
const dgram = require('dgram');
const fs = require('fs');
const path = require('path');
const { isDisabledEnvFlag } = require('./env-utils');

function resolveBackend(backendDir) {
  const explicit = (process.env.MANUS_SDK_BACKEND || '').toLowerCase();
  const exePath = process.env.MANUS_SDK_EXE
    || path.resolve(backendDir, '..', 'scripts', 'manus_sdk_client', 'bin', 'Release', 'ManusSdkClient.exe');
  const pyPath = process.env.MANUS_SDK_PY
    || path.resolve(backendDir, '..', 'scripts', 'manus_sdk_client', 'manus_sdk_client.py');

  if (explicit === 'python' || explicit === 'py') {
    return { kind: 'python', path: pyPath };
  }
  if (explicit === 'exe' || explicit === 'cpp') {
    return { kind: 'exe', path: exePath };
  }
  return { kind: 'python', path: pyPath };
}

function resolvePythonCommand() {
  if (process.env.MANUS_PYTHON) return process.env.MANUS_PYTHON;
  if (process.env.PYTHON) return process.env.PYTHON;
  if (process.env.CONDA_PREFIX) {
    const p = process.platform === 'win32'
      ? path.join(process.env.CONDA_PREFIX, 'python.exe')
      : path.join(process.env.CONDA_PREFIX, 'bin', 'python');
    if (fs.existsSync(p)) return p;
  }
  return process.platform === 'win32' ? 'python' : 'python3';
}

function createManusSdkService({ backendDir, log }) {
  const backend = resolveBackend(backendDir);
  const config = {
    enabled: !isDisabledEnvFlag(process.env.MANUS_SDK_ENABLED),
    backend,
    pythonCommand: resolvePythonCommand(),
    connectionMode: process.env.MANUS_CONNECTION_MODE || 'local',
    outPort: parseInt(process.env.MANUS_UDP_PORT || '9001', 10),
    trackerInPort: parseInt(process.env.MANUS_TRACKER_IN_PORT || '9002', 10),
    sendRate: parseInt(process.env.MANUS_SEND_RATE || '240', 10),
    trackerFeedEnabled: process.env.MANUS_TRACKER_FEED !== '0',
    autoRestart: process.env.MANUS_SDK_AUTORESTART !== '0',
    restartDelayMs: parseInt(process.env.MANUS_SDK_RESTART_DELAY_MS || '5000', 10)
  };

  let childProcess = null;
  let restartTimer = null;
  let runtimeDisabled = false;
  let isStopping = false;
  let trackerSocket = null;

  function forEachChunkLine(chunk, callback) {
    chunk.toString().split(/\r?\n/).forEach((line) => {
      const text = line.trim();
      if (text.length > 0) callback(text);
    });
  }

  function scheduleRestart(delayMs) {
    if (restartTimer) {
      clearTimeout(restartTimer);
      restartTimer = null;
    }
    log.warn(`[ManusSDK] ${delayMs}ms 后尝试自动重启...`);
    restartTimer = setTimeout(() => {
      restartTimer = null;
      start();
    }, delayMs);
  }

  function initTrackerSocket() {
    if (!config.trackerFeedEnabled || trackerSocket) return;
    trackerSocket = dgram.createSocket('udp4');
    trackerSocket.on('error', (err) => {
      log.warn(`[ManusSDK] tracker forward socket 错误: ${err.message}`);
    });
  }

  function forwardTrackerPose(pose) {
    if (!trackerSocket || !config.trackerFeedEnabled) return;
    try {
      const payload = Buffer.from(JSON.stringify(pose));
      trackerSocket.send(payload, config.trackerInPort, '127.0.0.1');
    } catch (err) {
      log.warn(`[ManusSDK] 转发 tracker 数据失败: ${err.message}`);
    }
  }

  function start() {
    isStopping = false;

    if (!config.enabled || runtimeDisabled || childProcess) {
      return;
    }

    if (!fs.existsSync(config.backend.path)) {
      runtimeDisabled = true;
      log.warn(`[ManusSDK] 客户端文件不存在，已跳过自动启动: ${config.backend.path}`);
      if (config.backend.kind === 'exe') {
        log.warn('[ManusSDK] 请先编译: scripts/manus_sdk_client/build.bat');
      } else {
        log.warn('[ManusSDK] Python 客户端找不到，请检查 scripts/manus_sdk_client/manus_sdk_client.py');
      }
      return;
    }

    initTrackerSocket();
    log.info(
      `[ManusSDK] Starting official SDK client: backend=${config.backend.kind}, ` +
      `mode=${config.connectionMode}, rate=${config.sendRate}Hz`
    );
    log.info(`[ManusSDK] Client path: ${config.backend.path}`);
    if (config.backend.kind === 'python') {
      log.info(`[ManusSDK] Python: ${config.pythonCommand}`);
    }

    const spawnEnv = {
      ...process.env,
      MANUS_CONNECTION_MODE: config.connectionMode,
      MANUS_OUT_HOST: '127.0.0.1',
      MANUS_OUT_PORT: String(config.outPort),
      MANUS_TRACKER_IN_PORT: String(config.trackerInPort),
      MANUS_SEND_RATE: String(config.sendRate),
      MANUS_TRACKER_FEED: config.trackerFeedEnabled ? '1' : '0',
      PYTHONIOENCODING: 'utf-8',
      PYTHONUTF8: '1'
    };

    if (config.backend.kind === 'python') {
      log.info(`[ManusSDK] Python 解释器: ${config.pythonCommand}`);
      childProcess = spawn(config.pythonCommand, ['-u', config.backend.path], {
        cwd: path.dirname(config.backend.path),
        env: spawnEnv,
        stdio: ['ignore', 'pipe', 'pipe']
      });
    } else {
      childProcess = spawn(config.backend.path, [], {
        cwd: path.dirname(config.backend.path),
        env: spawnEnv,
        stdio: ['ignore', 'pipe', 'pipe']
      });
    }

    childProcess.stdout.on('data', (chunk) => {
      forEachChunkLine(chunk, (line) => log.info(`[ManusSDK] ${line}`));
    });

    childProcess.stderr.on('data', (chunk) => {
      forEachChunkLine(chunk, (line) => log.warn(`[ManusSDK] ${line}`));
    });

    childProcess.on('error', (err) => {
      log.error(`[ManusSDK] 子进程启动失败: ${err.message}`);
      if (err.code === 'ENOENT') {
        runtimeDisabled = true;
      }
    });

    childProcess.on('exit', (code, signal) => {
      childProcess = null;
      log.warn(`[ManusSDK] 子进程已退出: code=${code ?? 'null'}, signal=${signal ?? 'none'}`);

      if (isStopping || runtimeDisabled || !config.autoRestart) {
        return;
      }
      scheduleRestart(config.restartDelayMs);
    });
  }

  function stop() {
    isStopping = true;

    if (restartTimer) {
      clearTimeout(restartTimer);
      restartTimer = null;
    }

    if (childProcess) {
      try { childProcess.kill('SIGTERM'); }
      catch (err) { log.warn(`[ManusSDK] 结束子进程失败: ${err.message}`); }
    }

    if (trackerSocket) {
      try { trackerSocket.close(); } catch (_) {}
      trackerSocket = null;
    }
  }

  return { config, start, stop, forwardTrackerPose };
}

module.exports = { createManusSdkService };
