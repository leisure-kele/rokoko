/**
 * Vive Tracker 读取服务
 *
 * 通过 scripts/vive_tracker_reader.py 子进程读取 OpenXR/SteamVR 的
 * Tracker 位姿（JSON Lines），回调给 app.js 做 WebSocket 广播与录制，
 * 并可选地以 UDP:9000 转发给 Unity。
 *
 * 当 Manus Core 联动开启时，应关闭到 Unity 的转发（由 manus-service
 * 广播 offset 后的手腕位姿），避免两路数据互相覆盖造成抖动。
 */
const { spawn } = require('child_process');
const dgram = require('dgram');
const fs = require('fs');
const path = require('path');

function createViveTrackerService({ backendDir, log, onPoseUpdate, forwardToUnity }) {
  const config = {
    enabled: process.env.VIVE_ENABLED !== '0',
    pythonCommand: process.env.VIVE_PYTHON || process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3'),
    scriptPath: process.env.VIVE_SCRIPT_PATH || path.resolve(backendDir, '..', 'scripts', 'vive_tracker_reader.py'),
    outputRate: parseInt(process.env.VIVE_RATE || '120', 10),
    autoRestart: process.env.VIVE_AUTORESTART !== '0',
    restartDelayMs: parseInt(process.env.VIVE_RESTART_DELAY_MS || '5000', 10),
    udpHost: '127.0.0.1',
    udpPort: parseInt(process.env.VIVE_UDP_PORT || '9000', 10),
    forwardToUnity: typeof forwardToUnity === 'boolean'
      ? forwardToUnity
      : (process.env.VIVE_FORWARD_TO_UNITY !== '0')
  };

  let childProcess = null;
  let restartTimer = null;
  let runtimeDisabled = false;
  let isStopping = false;
  let lineBuffer = '';
  let poseCount = 0;
  let udpSocket = null;

  function scheduleRestart(delayMs) {
    if (restartTimer) {
      clearTimeout(restartTimer);
      restartTimer = null;
    }
    log.warn(`[ViveTracker] ${delayMs}ms 后尝试自动重启...`);
    restartTimer = setTimeout(() => {
      restartTimer = null;
      start();
    }, delayMs);
  }

  function initUdp() {
    if (udpSocket) return;
    udpSocket = dgram.createSocket('udp4');
    log.info(`[ViveTracker] UDP target: ${config.udpHost}:${config.udpPort} (Unity forward=${config.forwardToUnity ? 'on' : 'off'})`);
  }

  // 当 forwardToUnity=false（Manus Core 接管 UDP:9000）时，手腕路径由
  // manus-service 广播 offset 后的版本。但 chest/head 这类非手腕 tracker
  // 不经过 Core，需要继续从 vive-tracker 直接广播，否则 Unity 端的
  // CalibrateAxes（按 C 校准 yaw）会拿不到参考 pose。
  function forwardUdp(data) {
    if (!udpSocket) return;
    const role = data && typeof data.role === 'string' ? data.role : '';
    const isHand = role.includes('wrist') || role.includes('hand');
    if (!config.forwardToUnity && isHand) return;
    const buf = Buffer.from(JSON.stringify(data));
    udpSocket.send(buf, config.udpPort, config.udpHost);
  }

  function processLine(line) {
    if (!line.startsWith('{')) return;
    try {
      const data = JSON.parse(line);
      if (data.type === 'pose') {
        const normalizedData = {
          ...data,
          arrivalTimestampMs: Date.now()
        };
        poseCount++;
        if (onPoseUpdate) {
          onPoseUpdate(normalizedData);
        }
        forwardUdp(normalizedData);
        if (poseCount === 1) {
          log.info(`[ViveTracker] 首次收到数据: ${normalizedData.role}`);
        }
        if (poseCount % 300 === 0) {
          log.info(`[ViveTracker] 已接收 ${poseCount} 条位姿数据`);
        }
      }
    } catch (_) {
      // 非 JSON 行忽略
    }
  }

  function start() {
    isStopping = false;

    if (!config.enabled || runtimeDisabled || childProcess) {
      return;
    }

    if (!fs.existsSync(config.scriptPath)) {
      runtimeDisabled = true;
      log.warn(`[ViveTracker] 脚本不存在，已跳过: ${config.scriptPath}`);
      return;
    }

    const args = [
      config.scriptPath,
      '--json',
      '--rate', `${config.outputRate}`
    ];

    initUdp();
    log.info(`[ViveTracker] Starting capture: rate=${config.outputRate}Hz, python=${config.pythonCommand}`);

    childProcess = spawn(config.pythonCommand, args, {
      cwd: backendDir,
      env: {
        ...process.env,
        PYTHONIOENCODING: 'utf-8',
        PYTHONUTF8: '1'
      },
      stdio: ['ignore', 'pipe', 'pipe']
    });

    childProcess.stdout.on('data', (chunk) => {
      lineBuffer += chunk.toString();
      const lines = lineBuffer.split('\n');
      lineBuffer = lines.pop();
      for (const line of lines) {
        const trimmed = line.trim();
        if (trimmed.length > 0) {
          processLine(trimmed);
        }
      }
    });

    childProcess.stderr.on('data', (chunk) => {
      chunk.toString().split(/\r?\n/).forEach((line) => {
        const text = line.trim();
        if (text.length > 0) {
          log.info(`[ViveTracker] ${text}`);
        }
      });
    });

    childProcess.on('error', (err) => {
      log.error(`[ViveTracker] 子进程启动失败: ${err.message}`);
      if (err.code === 'ENOENT') {
        runtimeDisabled = true;
        log.error('[ViveTracker] 未找到 Python，请设置 VIVE_PYTHON 环境变量。');
      }
    });

    childProcess.on('exit', (code, signal) => {
      childProcess = null;
      log.warn(`[ViveTracker] 子进程已退出: code=${code ?? 'null'}, signal=${signal ?? 'none'}`);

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
      try {
        childProcess.kill('SIGTERM');
      } catch (err) {
        log.warn(`[ViveTracker] 结束子进程失败: ${err.message}`);
      }
    }

    if (udpSocket) {
      try { udpSocket.close(); } catch (_) {}
      udpSocket = null;
    }
  }

  return { config, start, stop };
}

module.exports = { createViveTrackerService };
