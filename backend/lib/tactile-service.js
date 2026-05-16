/**
 * 矩侨触觉手套串口解析服务
 *
 * 以 921600 bps 监听指定 COM 口，按帧头 0xAA 0x55 0x03 0x99 拆帧，
 * 从两个分包中拼出 256 字节压力数组（以及陀螺仪等扩展字段），
 * 同时以 UDP 转发给本地 Unity 并以回调交给 app.js 做录制 / 广播。
 */
const { SerialPort } = require('serialport');
const dgram = require('dgram');
const { calculatePressureStats } = require('./tactile-stats');

const FRAME_HEADER = Buffer.from([0xAA, 0x55, 0x03, 0x99]);
const PRESSURE_DATA_LEN = 256;
const FIRST_PACKET_TOTAL_LEN = 2 + 128;
const SECOND_PACKET_TOTAL_LEN = 2 + 128 + 16;
const COMPLETE_FRAME_TOTAL_LEN = FIRST_PACKET_TOTAL_LEN + FRAME_HEADER.length + SECOND_PACKET_TOTAL_LEN + FRAME_HEADER.length;

function inferHandKey(device) {
  const explicitHand = typeof device?.hand === 'string' ? device.hand.trim().toLowerCase() : '';

  if (explicitHand === 'left' || explicitHand === 'right') {
    return explicitHand;
  }

  const candidates = [device?.name, device?.serialPort]
    .filter((value) => typeof value === 'string')
    .map((value) => value.toLowerCase());

  if (candidates.some((value) => value.includes('左') || value.includes('left'))) {
    return 'left';
  }

  if (candidates.some((value) => value.includes('右') || value.includes('right'))) {
    return 'right';
  }

  return null;
}

function buildExpectedPacketHeaders(handKey) {
  if (handKey === 'left') {
    return {
      firstPacketHeader: Buffer.from([0x01, 0x01]),
      secondPacketHeader: Buffer.from([0x02, 0x01]),
      sensorType: 0x01
    };
  }

  if (handKey === 'right') {
    return {
      firstPacketHeader: Buffer.from([0x01, 0x02]),
      secondPacketHeader: Buffer.from([0x02, 0x02]),
      sensorType: 0x02
    };
  }

  return null;
}

function clonePressureFrame(data) {
  return Buffer.isBuffer(data)
    ? Buffer.from(data)
    : Buffer.from(Array.isArray(data) ? data : []);
}

function subtractCalibrationFrame(rawFrame, calibrationBaseline) {
  const rawBuffer = clonePressureFrame(rawFrame);

  if (!Buffer.isBuffer(calibrationBaseline) || calibrationBaseline.length !== rawBuffer.length) {
    return rawBuffer;
  }

  const adjustedBuffer = Buffer.alloc(rawBuffer.length);

  for (let index = 0; index < rawBuffer.length; index++) {
    adjustedBuffer[index] = Math.max(0, rawBuffer[index] - calibrationBaseline[index]);
  }

  return adjustedBuffer;
}

function createTactileService({ devices, baudRate, udpHost, log, onPressureFrame, onRecordedPressureFrame }) {
  const deviceStates = {};

  function getManagedDeviceStates() {
    return devices
      .map((device) => deviceStates[device.serialPort])
      .filter(Boolean);
  }

  function initializeUDP() {
    devices.forEach((device) => {
      const client = dgram.createSocket('udp4');
      const handKey = inferHandKey(device);

      client.on('error', (err) => {
        log.error(`${device.name}设备 UDP 错误: ${err.message}`);
        client.close();
      });

      deviceStates[device.serialPort] = {
        name: device.name,
        handKey,
        expectedHeaders: buildExpectedPacketHeaders(handKey),
        udpPort: device.udpPort,
        udpClient: client,
        incomingBuffer: Buffer.alloc(0),
        packetCount: 0,
        frameSequence: 0,
        calibrationBaseline: null,
        calibrationAppliedAt: 0,
        latestRawPressureFrame: null,
        latestRawTimestamp: 0,
        streamStarted: false,
        serialPort: null
      };

      log.info(`${device.name}设备 UDP 已初始化 → ${udpHost}:${device.udpPort}`);
    });
  }

  function buildPressureFramePayload(state, data) {
    state.frameSequence += 1;
    const arrivalTimestampMs = Date.now();

    return {
      device: state.name,
      pressureData: Array.from(data),
      timestamp: arrivalTimestampMs,
      sourceTimestampMs: arrivalTimestampMs,
      arrivalTimestampMs,
      sourceSequence: state.frameSequence,
      sensorType: state.lastSensorType,
      stats: calculatePressureStats(state.name, data)
    };
  }

  function emitRecordedPressureFrame(payload) {
    if (typeof onRecordedPressureFrame === 'function') {
      onRecordedPressureFrame(payload);
    }
  }

  function emitPressureFrame(payload) {
    if (typeof onPressureFrame === 'function') {
      onPressureFrame(payload);
    }
  }

  function getCalibrationStatus() {
    const managedStates = getManagedDeviceStates();
    const active = managedStates.length > 0 && managedStates.every((state) => Buffer.isBuffer(state.calibrationBaseline));
    const appliedAt = active
      ? Math.max(...managedStates.map((state) => state.calibrationAppliedAt || 0))
      : 0;

    return {
      active,
      appliedAt,
      devices: managedStates.map((state) => ({
        name: state.name,
        hasBaseline: Buffer.isBuffer(state.calibrationBaseline),
        latestRawTimestamp: state.latestRawTimestamp || 0
      }))
    };
  }

  function captureCalibrationSnapshot(options = {}) {
    const {
      allowPartial = true,
      clearMissingBaselines = false,
      failIfNoData = true
    } = options && typeof options === 'object' ? options : {};
    const maxFrameAgeMs = Number.isFinite(Number(options?.maxFrameAgeMs)) && Number(options.maxFrameAgeMs) > 0
      ? Number(options.maxFrameAgeMs)
      : 0;
    const now = Date.now();
    const managedStates = getManagedDeviceStates();
    const availableStates = managedStates.filter((state) => (
      Buffer.isBuffer(state.latestRawPressureFrame)
      && (!maxFrameAgeMs || (now - (state.latestRawTimestamp || 0)) <= maxFrameAgeMs)
    ));
    const missingStates = managedStates.filter((state) => !availableStates.includes(state));
    const appliedAt = now;

    if (!allowPartial && missingStates.length > 0) {
      return {
        ok: false,
        error: `${missingStates.map((state) => state.name).join('、')} 未收到压力数据，无法完成全量校准`
      };
    }

    if (clearMissingBaselines) {
      missingStates.forEach((state) => {
        state.calibrationBaseline = null;
        state.calibrationAppliedAt = 0;
      });
    }

    if (availableStates.length === 0) {
      if (!failIfNoData) {
        return {
          ok: true,
          appliedAt,
          warning: clearMissingBaselines
            ? '所有设备均未收到压力数据，已清空旧零点，本条将使用未清零触觉数据'
            : '所有设备均未收到压力数据，本条将使用当前零点状态继续',
          status: getCalibrationStatus()
        };
      }

      return {
        ok: false,
        error: '所有设备均未收到压力数据，无法校准'
      };
    }

    // 只对有数据的设备执行校准
    availableStates.forEach((state) => {
      state.calibrationBaseline = clonePressureFrame(state.latestRawPressureFrame);
      state.calibrationAppliedAt = appliedAt;
    });

    const warning = missingStates.length > 0
      ? (
        clearMissingBaselines
          ? `${missingStates.map((state) => state.name).join('、')} 未收到最新压力数据，已清空旧零点并使用未清零数据继续`
          : `${missingStates.map((state) => state.name).join('、')} 未连接，仅校准了已连接的设备`
      )
      : '';

    return {
      ok: true,
      appliedAt,
      warning,
      status: getCalibrationStatus()
    };
  }

  function sendUDP(serialPortName, data, payload) {
    const state = deviceStates[serialPortName];

    if (!state || !state.udpClient || data.length !== PRESSURE_DATA_LEN) {
      log.error(`${state?.name || serialPortName} 数据长度错误: ${data ? data.length : 'null'}`);
      return;
    }

    state.udpClient.send(data, 0, data.length, state.udpPort, udpHost, (err) => {
      if (err) {
        log.error(`${state.name}设备 UDP 发送失败: ${err.message}`);
        return;
      }

      state.packetCount++;
      if (state.packetCount % 100 === 0) {
        log.info(`${state.name}设备 已发送 ${state.packetCount} 个数据包`);
      }

      emitPressureFrame(payload);
    });
  }

  function findSyncPrefix(buffer, expectedHeaders) {
    if (!expectedHeaders) {
      return -1;
    }

    return buffer.indexOf(Buffer.concat([FRAME_HEADER, expectedHeaders.firstPacketHeader]));
  }

  function parseCompleteFrame(frameBuffer, expectedHeaders) {
    if (!expectedHeaders || frameBuffer.length < COMPLETE_FRAME_TOTAL_LEN) {
      return null;
    }

    const firstPacket = frameBuffer.slice(0, FIRST_PACKET_TOTAL_LEN);
    const middleMarker = frameBuffer.slice(FIRST_PACKET_TOTAL_LEN, FIRST_PACKET_TOTAL_LEN + FRAME_HEADER.length);
    const secondPacketStart = FIRST_PACKET_TOTAL_LEN + FRAME_HEADER.length;
    const secondPacket = frameBuffer.slice(secondPacketStart, secondPacketStart + SECOND_PACKET_TOTAL_LEN);
    const lastMarker = frameBuffer.slice(secondPacketStart + SECOND_PACKET_TOTAL_LEN, COMPLETE_FRAME_TOTAL_LEN);

    if (!middleMarker.equals(FRAME_HEADER) || !lastMarker.equals(FRAME_HEADER)) {
      return null;
    }

    if (!firstPacket.slice(0, 2).equals(expectedHeaders.firstPacketHeader)) {
      return null;
    }

    if (!secondPacket.slice(0, 2).equals(expectedHeaders.secondPacketHeader)) {
      return null;
    }

    return {
      sensorType: expectedHeaders.sensorType,
      pressureData: Buffer.concat([
        firstPacket.slice(2, 2 + 128),
        secondPacket.slice(2, 2 + 128)
      ])
    };
  }

  function processBufferData(serialPortName) {
    const state = deviceStates[serialPortName];

    if (!state || state.incomingBuffer.length < FRAME_HEADER.length) {
      return;
    }

    if (!state.expectedHeaders) {
      log.warn(`${state.name}设备 无法推断左右手，维持原始缓冲但跳过解析`);
      return;
    }

    if (!state.streamStarted) {
      const syncIndex = findSyncPrefix(state.incomingBuffer, state.expectedHeaders);

      if (syncIndex < 0) {
        const keepLength = FRAME_HEADER.length + state.expectedHeaders.firstPacketHeader.length - 1;
        state.incomingBuffer = state.incomingBuffer.slice(-keepLength);
        return;
      }

      if (syncIndex > 0) {
        log.debug(`${state.name}设备 丢弃 ${syncIndex} 字节的前导噪声数据`);
        state.incomingBuffer = state.incomingBuffer.slice(syncIndex);
      }

      state.incomingBuffer = state.incomingBuffer.slice(FRAME_HEADER.length);
      state.streamStarted = true;
    }

    while (state.incomingBuffer.length >= COMPLETE_FRAME_TOTAL_LEN) {
      const candidateFrame = state.incomingBuffer.slice(0, COMPLETE_FRAME_TOTAL_LEN);
      const parsed = parseCompleteFrame(candidateFrame, state.expectedHeaders);

      if (!parsed) {
        state.incomingBuffer = state.incomingBuffer.slice(1);
        continue;
      }

      state.incomingBuffer = state.incomingBuffer.slice(COMPLETE_FRAME_TOTAL_LEN);

      if (parsed.pressureData.length !== PRESSURE_DATA_LEN) {
        log.error(`${state.name}设备 数据长度错误: ${parsed.pressureData.length} != ${PRESSURE_DATA_LEN}`);
        continue;
      }

      state.latestRawPressureFrame = clonePressureFrame(parsed.pressureData);
      state.latestRawTimestamp = Date.now();
      state.lastSensorType = parsed.sensorType;

      const adjustedData = subtractCalibrationFrame(parsed.pressureData, state.calibrationBaseline);
      const payload = buildPressureFramePayload(state, adjustedData);

      log.debug(`${state.name}设备 完整双包压力帧已组成`);
      emitRecordedPressureFrame(payload);
      sendUDP(serialPortName, adjustedData, payload);
    }
  }

  function initializeSerial() {
    devices.forEach((device) => {
      const serialPort = new SerialPort({
        path: device.serialPort,
        baudRate: baudRate,
        dataBits: 8,
        stopBits: 1,
        parity: 'none',
        flowControl: false
      });

      if (!deviceStates[device.serialPort]) {
        deviceStates[device.serialPort] = {};
      }
      deviceStates[device.serialPort].serialPort = serialPort;

      serialPort.on('data', (chunk) => {
        const state = deviceStates[device.serialPort];
        state.incomingBuffer = Buffer.concat([state.incomingBuffer, chunk]);
        log.debug(`${device.name}设备 接收 ${chunk.length} 字节，缓冲区: ${state.incomingBuffer.length}B`);
        processBufferData(device.serialPort);
      });

      serialPort.on('open', () => {
        log.info(`${device.name}设备 已打开 (${device.serialPort} @ ${baudRate} bps)`);
      });

      serialPort.on('error', (err) => {
        log.error(`${device.name}设备 串口错误: ${err.message}`);
      });

      serialPort.on('close', () => {
        log.info(`${device.name}设备 已关闭`);
      });
    });
  }

  function stop() {
    Object.values(deviceStates).forEach((state) => {
      if (state.serialPort && state.serialPort.isOpen) {
        state.serialPort.close();
      }
    });

    Object.values(deviceStates).forEach((state) => {
      if (state.udpClient) {
        state.udpClient.close();
      }
    });
  }

  return {
    captureCalibrationSnapshot,
    getCalibrationStatus,
    initializeUDP,
    initializeSerial,
    stop
  };
}

module.exports = {
  createTactileService
};
