const dgram = require('dgram');

/**
 * Manus 骨骼数据接收服务
 *
 * 监听 C++ ManusSdkClient（或 Unity 插件）发来的 UDP 数据包（JSON 格式），解析后：
 *   1. 回调通知 app.js（用于 WebSocket 广播 + 录制存储完整骨骼）
 *   2. 维护最新状态供查询
 *   3. 从骨骼流里抽取 l_hand / r_hand 节点的世界位姿（Core 已经把
 *      Dashboard 校准的 tracker-to-wrist offset 应用进去了），以 Vive
 *      pose 相同的 JSON 格式转发到 UDP:9000 给 Unity，同时回调
 *      onWristPose 让 recorder / 前端消费这份"对齐后的手腕位姿"。
 *      这样 Unity 的手腕位置就和 Manus 骨骼完全同源，不会出现
 *      Vive 原始 tracker 位置和 Manus 手骨骼差了一截的情况。
 */
function createManusService({ log, onSkeletonData, onWristPose, onTrackerData }) {
  const config = {
    listenPort: parseInt(process.env.MANUS_UDP_PORT || '9001', 10),
    listenHost: '0.0.0.0',
    wristForwardHost: process.env.VIVE_UDP_HOST || '127.0.0.1',
    wristForwardPort: parseInt(process.env.VIVE_UDP_PORT || '9000', 10),
    wristForwardEnabled: process.env.MANUS_WRIST_FORWARD !== '0'
  };

  let server = null;
  let wristSocket = null;
  let packetCount = 0;
  const latestData = new Map(); // 'left' | 'right' → latest skeleton object

  function initWristSocket() {
    if (wristSocket || !config.wristForwardEnabled) return;
    wristSocket = dgram.createSocket('udp4');
    wristSocket.on('error', (err) => {
      log.warn(`[Manus] wrist-forward socket 错误: ${err.message}`);
    });
    log.info(`[Manus] 手腕位姿广播 → ${config.wristForwardHost}:${config.wristForwardPort} (替代 raw Vive)`);
  }

  // 兼容两套骨骼命名：旧版 manus_sdk_client README 使用 l_hand/r_hand，
  // 当前实际输出已变为 hand_l/hand_r。
  function findWristBone(bones, side) {
    if (!Array.isArray(bones)) return null;
    const candidates = side === 'left'
      ? ['l_hand', 'hand_l']
      : ['r_hand', 'hand_r'];
    for (const b of bones) {
      if (b && candidates.includes(b.name)) return b;
    }
    return null;
  }

  function inferHandFromBones(frame) {
    if (findWristBone(frame.bones, 'left')) return 'left';
    if (findWristBone(frame.bones, 'right')) return 'right';
    return frame.hand === 'left' || frame.hand === 'right' ? frame.hand : '';
  }

  function toWristPose(frame) {
    const hand = inferHandFromBones(frame);
    const wrist = findWristBone(frame.bones, hand);
    if (!wrist || !Array.isArray(wrist.pos) || !Array.isArray(wrist.rot)) return null;
    const [px, py, pz] = wrist.pos;
    const [qx, qy, qz, qw] = wrist.rot;
    // Vive 没喂 Core 时 Manus 的 hand 根节点世界坐标塌到 (0,0,0)——此时
    // 根本没有有效的"已对齐手腕位姿"可发布，直接跳过，别让前端以为
    // Vive 在工作。
    if (px === 0 && py === 0 && pz === 0) return null;
    return {
      type: 'pose',
      role: hand === 'left' ? 'left_wrist' : 'right_wrist',
      source: 'manus_core',   // 标记数据源，方便 recorder / 前端区分
      gloveId: frame.gloveId,
      timestamp: frame.timestamp,
      position:    { x: px, y: py, z: pz },
      orientation: { x: qx, y: qy, z: qz, w: qw }
    };
  }

  function broadcastWrist(pose) {
    if (!pose) return;
    if (wristSocket) {
      try {
        const buf = Buffer.from(JSON.stringify(pose));
        wristSocket.send(buf, config.wristForwardPort, config.wristForwardHost);
      } catch (err) {
        log.warn(`[Manus] 转发手腕位姿失败: ${err.message}`);
      }
    }
    if (onWristPose) {
      try { onWristPose(pose); }
      catch (err) { log.warn(`[Manus] onWristPose 回调异常: ${err.message}`); }
    }
  }

  function start() {
    if (server) return;

    initWristSocket();

    server = dgram.createSocket('udp4');

    server.on('message', (msg) => {
      try {
        const data = JSON.parse(msg.toString('utf-8'));
        if (data.type === 'manus_tracker') {
          const arrivalTimestampMs = Date.now();
          const normalizedTracker = {
            ...data,
            arrivalTimestampMs
          };
          if (onTrackerData) {
            onTrackerData(normalizedTracker);
          }
          return;
        }
        if (data.type !== 'manus_skeleton') return;
        const arrivalTimestampMs = Date.now();
        const normalizedData = {
          ...data,
          arrivalTimestampMs
        };

        packetCount++;
        latestData.set(normalizedData.hand, normalizedData);

        if (onSkeletonData) {
          onSkeletonData(normalizedData);
        }

        const wristPose = toWristPose(data);
        broadcastWrist(wristPose);

        if (packetCount === 1) {
          log.info(`[Manus] 首次收到骨骼数据: ${normalizedData.hand} 手, ${(normalizedData.bones || []).length} 个骨骼`);
          if (wristPose) {
            log.info(`[Manus] 首次转发手腕位姿 role=${wristPose.role}, 位置已应用 Dashboard offset`);
          } else {
            log.warn(`[Manus] 骨骼流里未找到 l_hand/r_hand 节点，手腕转发暂时无效`);
          }
        }
        if (packetCount % 600 === 0) {
          log.info(`[Manus] 已接收 ${packetCount} 帧骨骼数据`);
        }
      } catch (_) {
        // 忽略非 JSON 包
      }
    });

    server.on('error', (err) => {
      log.error(`[Manus] UDP 监听错误: ${err.message}`);
      server.close();
      server = null;
    });

    server.bind(config.listenPort, config.listenHost, () => {
      log.info(`[Manus] UDP listener ready: ${config.listenHost}:${config.listenPort}`);
    });
  }

  function stop() {
    if (server) {
      server.close();
      server = null;
    }
    if (wristSocket) {
      try { wristSocket.close(); } catch (_) {}
      wristSocket = null;
    }
  }

  function getLatest() {
    return Object.fromEntries(latestData);
  }

  return { config, start, stop, getLatest };
}

module.exports = { createManusService };
