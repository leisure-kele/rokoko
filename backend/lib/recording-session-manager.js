/**
 * 录制会话管理器
 *
 * 负责创建按时间戳命名的 data_raw 会话目录，
 * 将触觉 / Manus / Vive / 音频等多路数据聚合写入对应的 jsonl 文件，
 * 并维护会话元数据（开始/结束时间、左右手版本、设备列表等）。
 */
const fs = require('fs');
const path = require('path');
const readline = require('readline');
const { normalizeBacksoundProfile } = require('./backsound-profile');

const PRESSURE_DATA_LENGTH = 256;
const EMPTY_PRESSURE_FRAME = Object.freeze(new Array(PRESSURE_DATA_LENGTH).fill(0));
const RECORDING_SESSION_META_FILE_NAME = 'recording_session_meta.json';
const BLOCK_META_FILE_NAME = 'block_meta.json';
const OPERATION_FAIL_REASON_CODES = new Set(['operation_failed', 'manual_failed']);

function padNumber(value, width) {
  return `${value}`.padStart(width, '0');
}

function formatFileTimestamp(date = new Date()) {
  return [
    date.getFullYear(),
    padNumber(date.getMonth() + 1, 2),
    padNumber(date.getDate(), 2)
  ].join('') + '_' + [
    padNumber(date.getHours(), 2),
    padNumber(date.getMinutes(), 2),
    padNumber(date.getSeconds(), 2)
  ].join('') + '_' + padNumber(date.getMilliseconds(), 3);
}

function normalizeBlockField(value, fieldName) {
  return String(value ?? '');
}

function normalizeBlockDate(value) {
  return String(value ?? '');
}

function normalizeTargetSessionCount(value) {
  return String(value ?? '');
}

function buildBlockId(blockMeta) {
  return [
    blockMeta.date,
    blockMeta.operatorId,
    blockMeta.taskCode,
    blockMeta.blockIndex
  ].join('_');
}

function promptLine(rl, question) {
  return new Promise((resolve) => {
    rl.question(question, (answer) => resolve(String(answer ?? '')));
  });
}

async function promptDirectBlockMetadata() {
  const rl = readline.createInterface({
    input: process.stdin,
    output: process.stdout
  });

  try {
    const date = normalizeBlockDate(await promptLine(rl, 'Block date (YYYYMMDD, e.g. 20260513): '));
    const operatorId = normalizeBlockField(await promptLine(rl, 'Operator ID (e.g. OP01): '), 'operator id');
    const taskCode = normalizeBlockField(await promptLine(rl, 'Task code (e.g. A1): '), 'task code');
    const blockIndex = normalizeBlockField(await promptLine(rl, 'Block index (e.g. T03): '), 'block index');
    const targetSessionCount = normalizeTargetSessionCount(
      await promptLine(rl, 'Target session count (e.g. 20): ')
    );
    const blockMeta = {
      mode: 'direct_calibration_prompt',
      date,
      operatorId,
      taskCode,
      blockIndex,
      targetSessionCount,
      createdAt: new Date().toISOString()
    };
    return {
      ...blockMeta,
      blockId: buildBlockId(blockMeta)
    };
  } finally {
    rl.close();
  }
}

function createEmptyFrame() {
  return EMPTY_PRESSURE_FRAME.slice();
}

function ensureParentDir(filePath) {
  return fs.promises.mkdir(path.dirname(filePath), { recursive: true });
}

function createWriteStream(filePath) {
  return fs.createWriteStream(filePath, { encoding: 'utf8' });
}

function closeWriteStream(stream) {
  return new Promise((resolve, reject) => {
    let settled = false;

    function finish(err) {
      if (settled) {
        return;
      }
      settled = true;
      if (err) {
        reject(err);
      } else {
        resolve();
      }
    }

    stream.once('error', finish);
    stream.end(() => finish());
  });
}

function clonePressureData(pressureData) {
  if (!Array.isArray(pressureData)) {
    return createEmptyFrame();
  }

  if (pressureData.length >= PRESSURE_DATA_LENGTH) {
    return pressureData.slice(0, PRESSURE_DATA_LENGTH);
  }

  return pressureData.concat(new Array(PRESSURE_DATA_LENGTH - pressureData.length).fill(0));
}

function resolveNumericTimestamp(...candidates) {
  for (const candidate of candidates) {
    if (typeof candidate === 'bigint') {
      return Number(candidate);
    }

    if (Number.isFinite(candidate)) {
      return candidate;
    }
  }

  return 0;
}

function stringifyMonotonicNs(value) {
  if (typeof value === 'bigint') {
    return value.toString();
  }

  if (Number.isFinite(value)) {
    return Math.trunc(value).toString();
  }

  return '0';
}

function resolveRecentUnixTimestamp(candidate, fallbackUnixMs = Date.now()) {
  if (!Number.isFinite(candidate)) {
    return fallbackUnixMs;
  }

  if (Math.abs(fallbackUnixMs - candidate) > 30000) {
    return fallbackUnixMs;
  }

  return candidate;
}

function resolvePcTimestamp(session, frame = {}) {
  const explicitMonotonicNs = resolveNumericTimestamp(
    frame.pcArrivalMonotonicNs,
    frame.pc_arrival_monotonic_ns
  );
  const explicitUnixMs = resolveNumericTimestamp(
    frame.pcArrivalUnixMs,
    frame.pc_arrival_unix_ms,
    frame.arrivalTimestampMs,
    frame.receiveTimestampMs,
    frame.receiveTimestamp
  );
  const explicitIso = typeof frame.pcArrivalIso === 'string'
    ? frame.pcArrivalIso
    : (typeof frame.pc_arrival_iso === 'string' ? frame.pc_arrival_iso : '');

  const fallbackMonotonicNs = Number(process.hrtime.bigint() - session.monotonicOriginNs);

  if (explicitMonotonicNs > 0 || explicitUnixMs > 0 || explicitIso) {
    const unixMs = explicitUnixMs > 0 ? explicitUnixMs : Date.now();
    return {
      pcArrivalMonotonicNs: explicitMonotonicNs > 0 ? explicitMonotonicNs : fallbackMonotonicNs,
      pcArrivalUnixMs: unixMs,
      pcArrivalIso: explicitIso || new Date(unixMs).toISOString()
    };
  }

  const unixMs = Date.now();
  return {
    pcArrivalMonotonicNs: fallbackMonotonicNs,
    pcArrivalUnixMs: unixMs,
    pcArrivalIso: new Date(unixMs).toISOString()
  };
}

function buildPcTimestampFromUnixMs(session, unixMs, iso = '') {
  const resolvedUnixMs = Number.isFinite(unixMs) ? unixMs : Date.now();
  const anchorUnixMs = Number.isFinite(session.captureAnchorUnixMs)
    ? session.captureAnchorUnixMs
    : session.startedAtMs;

  return {
    pcArrivalMonotonicNs: Math.round((resolvedUnixMs - anchorUnixMs) * 1e6),
    pcArrivalUnixMs: resolvedUnixMs,
    pcArrivalIso: iso || new Date(resolvedUnixMs).toISOString()
  };
}

class JsonlRecorder {
  constructor({ filePath }) {
    this.filePath = filePath;
    this.stream = null;
    this.recordCount = 0;
    this.lastError = null;
    this.isClosing = false;
  }

  async initialize() {
    await ensureParentDir(this.filePath);
    this.stream = createWriteStream(this.filePath);
    this.stream.on('error', (error) => {
      this.lastError = error;
    });
  }

  appendRecord(record) {
    if (this.isClosing) {
      throw new Error('JsonlRecorder 正在关闭，无法继续写入');
    }

    if (this.lastError) {
      throw this.lastError;
    }

    this.recordCount += 1;
    this.stream.write(`${JSON.stringify(record)}\n`);
  }

  async close() {
    this.isClosing = true;

    if (!this.stream) {
      return;
    }

    const stream = this.stream;
    this.stream = null;
    await closeWriteStream(stream);

    if (this.lastError) {
      throw this.lastError;
    }
  }
}

function createRecordingSessionManager({
  repoRoot = path.resolve(__dirname, '..', '..'),
  directCalibrationPromptMode = false,
  tactileConfigs = {
    left: { deviceName: 'left_hand', version: 'unknown-left' },
    right: { deviceName: 'right_hand', version: 'unknown-right' }
  },
  log = { info() {}, warn() {}, error() {}, debug() {} },
  onStatusChange = () => {}
} = {}) {
  const offlineAlignRoot = path.join(repoRoot, 'offline_align');
  const dataRawRoot = path.join(offlineAlignRoot, 'data_raw');
  const djiRawRoot = path.join(offlineAlignRoot, 'dji_raw');
  const blocksetRoot = path.join(offlineAlignRoot, 'blockset');
  const blockdjiRoot = path.join(offlineAlignRoot, 'blockdji');
  const directMode = Boolean(directCalibrationPromptMode);

  const state = {
    status: 'idle',
    activeSession: null,
    lastCompletedSession: null,
    lastCompletedSessionRecord: null,
    lastError: null,
    stopPromise: null,
    rawWorkspacePrepared: false,
    activeBlock: null
  };

  async function readJsonFile(filePath) {
    try {
      const text = await fs.promises.readFile(filePath, 'utf8');
      const payload = JSON.parse(text);
      return payload && typeof payload === 'object' ? payload : null;
    } catch (error) {
      if (error && error.code === 'ENOENT') {
        return null;
      }
      throw error;
    }
  }

  async function getExistingBlockStats(sessionsRootDir) {
    let entries = [];
    try {
      entries = await fs.promises.readdir(sessionsRootDir, { withFileTypes: true });
    } catch (error) {
      if (!error || error.code !== 'ENOENT') {
        throw error;
      }
    }

    const sessionDirs = entries.filter((entry) => entry.isDirectory());
    let operationFailedSessionCount = 0;
    let otherFailedSessionCount = 0;
    for (const entry of sessionDirs) {
      const meta = await readJsonFile(path.join(sessionsRootDir, entry.name, RECORDING_SESSION_META_FILE_NAME));
      if (meta && (meta.fail || meta.failed)) {
        if (OPERATION_FAIL_REASON_CODES.has(meta.failReasonCode || 'manual_failed')) {
          operationFailedSessionCount += 1;
        } else {
          otherFailedSessionCount += 1;
        }
      }
    }
    const failedSessionCount = operationFailedSessionCount + otherFailedSessionCount;
    return {
      collectedSessionCount: sessionDirs.length,
      successfulSessionCount: Math.max(0, sessionDirs.length - failedSessionCount),
      operationFailedSessionCount,
      otherFailedSessionCount,
      manualFailedSessionCount: failedSessionCount
    };
  }

  async function prepareDirectBlockWorkspace() {
    if (state.activeBlock) {
      state.rawWorkspacePrepared = true;
      return state.activeBlock;
    }

    const blockMeta = await promptDirectBlockMetadata();
    const blockRootDir = path.join(blocksetRoot, blockMeta.blockId);
    const blockMetaPath = path.join(blockRootDir, BLOCK_META_FILE_NAME);
    const sessionsRootDir = path.join(blockRootDir, 'sessions');

    await Promise.all([
      fs.promises.mkdir(sessionsRootDir, { recursive: true }),
      fs.promises.mkdir(path.join(blockdjiRoot, 'h_raw'), { recursive: true }),
      fs.promises.mkdir(path.join(blockdjiRoot, 'r_raw'), { recursive: true }),
      fs.promises.mkdir(path.join(blockdjiRoot, 'l_raw'), { recursive: true })
    ]);
    const existingBlockMeta = await readJsonFile(blockMetaPath);
    const activeBlockMeta = existingBlockMeta || blockMeta;
    if (!existingBlockMeta) {
      await fs.promises.writeFile(
        blockMetaPath,
        `${JSON.stringify(blockMeta, null, 2)}\n`,
        'utf8'
      );
    }
    const existingStats = await getExistingBlockStats(sessionsRootDir);

    state.activeBlock = {
      blockId: blockMeta.blockId,
      blockMeta: activeBlockMeta,
      blockRootDir,
      sessionsRootDir,
      blockMetaPath,
      collectedSessionCount: existingStats.collectedSessionCount,
      successfulSessionCount: existingStats.successfulSessionCount,
      operationFailedSessionCount: existingStats.operationFailedSessionCount,
      otherFailedSessionCount: existingStats.otherFailedSessionCount,
      manualFailedSessionCount: existingStats.manualFailedSessionCount
    };
    state.rawWorkspacePrepared = true;
    log.info(`Direct block prepared: ${path.relative(repoRoot, blockRootDir).replace(/\\/g, '/')}`);
    return state.activeBlock;
  }

  async function prepareRawWorkspaceForNewRound() {
    if (state.rawWorkspacePrepared) {
      return;
    }

    if (directMode) {
      await prepareDirectBlockWorkspace();
      return;
    }

    await Promise.all([
      fs.promises.mkdir(dataRawRoot, { recursive: true }),
      fs.promises.mkdir(path.join(djiRawRoot, 'h_raw'), { recursive: true }),
      fs.promises.mkdir(path.join(djiRawRoot, 'r_raw'), { recursive: true }),
      fs.promises.mkdir(path.join(djiRawRoot, 'l_raw'), { recursive: true })
    ]);
    state.rawWorkspacePrepared = true;
  }

  function emitStatus() {
    if (typeof onStatusChange === 'function') {
      onStatusChange(getStatus());
    }
  }

  function normalizeHandKey(deviceName) {
    if (deviceName === tactileConfigs.left.deviceName || deviceName === 'left_hand' || deviceName === 'left') {
      return 'left';
    }

    if (deviceName === tactileConfigs.right.deviceName || deviceName === 'right_hand' || deviceName === 'right') {
      return 'right';
    }

    return null;
  }

  function getSessionSummary(session) {
    if (!session) {
      return null;
    }

    const recordingSessionMeta = session.recordingSessionMeta && typeof session.recordingSessionMeta === 'object'
      ? session.recordingSessionMeta
      : null;
    const failed = Boolean(recordingSessionMeta && (recordingSessionMeta.fail || recordingSessionMeta.failed));

    return {
      sessionId: session.sessionId,
      blockId: session.blockId || null,
      status: failed ? 'failed' : 'completed',
      fail: failed,
      failed,
      failReasonCode: recordingSessionMeta?.failReasonCode || null,
      failReason: recordingSessionMeta?.failReason || null,
      failedAtIso: recordingSessionMeta?.failedAtIso || null,
      startedAtMs: session.startedAtMs,
      captureAnchorUnixMs: session.captureAnchorUnixMs,
      captureAnchorIso: session.captureAnchorIso,
      paths: {
        sessionRoot: path.relative(repoRoot, session.sessionRootDir).replace(/\\/g, '/'),
        blockRoot: session.blockRootDir
          ? path.relative(repoRoot, session.blockRootDir).replace(/\\/g, '/')
          : null,
        tactile: {
          left: path.relative(repoRoot, session.paths.tactile.left).replace(/\\/g, '/'),
          right: path.relative(repoRoot, session.paths.tactile.right).replace(/\\/g, '/')
        },
        vive: path.relative(repoRoot, session.paths.viveRaw).replace(/\\/g, '/'),
        viveRaw: path.relative(repoRoot, session.paths.viveRaw).replace(/\\/g, '/'),
        coreTracker: path.relative(repoRoot, session.paths.coreTracker).replace(/\\/g, '/'),
        manus: path.relative(repoRoot, session.paths.manus).replace(/\\/g, '/'),
        soundCapture: {
          directory: path.relative(repoRoot, session.paths.soundCaptureDir).replace(/\\/g, '/'),
          audio: session.paths.audioCapture
            ? path.relative(repoRoot, session.paths.audioCapture).replace(/\\/g, '/')
            : null,
          metadata: session.paths.audioCaptureMetadata
            ? path.relative(repoRoot, session.paths.audioCaptureMetadata).replace(/\\/g, '/')
            : null
        }
      },
      frameCounts: {
        tactile: { ...session.frameCounts.tactile },
        vive: session.frameCounts.viveRaw,
        viveRaw: session.frameCounts.viveRaw,
        coreTracker: session.frameCounts.coreTracker,
        manus: session.frameCounts.manus,
        audio: session.frameCounts.audio
      }
    };
  }

  function getBlockStats() {
    if (!state.activeBlock) {
      return null;
    }
    return {
      blockId: state.activeBlock.blockId,
      targetSessionCount: state.activeBlock.blockMeta?.targetSessionCount || null,
      collectedSessionCount: state.activeBlock.collectedSessionCount || 0,
      successfulSessionCount: state.activeBlock.successfulSessionCount || 0,
      operationFailedSessionCount: state.activeBlock.operationFailedSessionCount || 0,
      otherFailedSessionCount: state.activeBlock.otherFailedSessionCount || 0,
      manualFailedSessionCount: state.activeBlock.manualFailedSessionCount || 0
    };
  }

  function getStatus() {
    return {
      status: state.status,
      isRecording: state.status === 'recording',
      tactileVersions: {
        left: tactileConfigs.left.version,
        right: tactileConfigs.right.version
      },
      activeSession: getSessionSummary(state.activeSession),
      lastCompletedSession: state.lastCompletedSession,
      blockStats: getBlockStats(),
      error: state.lastError
    };
  }

  async function createSession({ captureAnchorUnixMs, captureAnchorIso } = {}) {
    if (!state.rawWorkspacePrepared) {
      await prepareRawWorkspaceForNewRound();
    }

    const nowUnixMs = Date.now();
    const resolvedCaptureAnchorUnixMs = resolveRecentUnixTimestamp(captureAnchorUnixMs, nowUnixMs);
    const captureAnchorDeltaNs = BigInt(Math.max(0, Math.round((nowUnixMs - resolvedCaptureAnchorUnixMs) * 1e6)));
    const sessionId = `data_raw_${formatFileTimestamp()}`;
    const sessionRootDir = directMode && state.activeBlock
      ? path.join(state.activeBlock.sessionsRootDir, sessionId)
      : path.join(dataRawRoot, sessionId);
    const tactileSessionDir = path.join(sessionRootDir, 'tactile_raw');
    const viveSessionDir = path.join(sessionRootDir, 'vive_raw');
    const coreTrackerSessionDir = path.join(sessionRootDir, 'core_tracker');
    const manusSessionDir = path.join(sessionRootDir, 'manus_raw');
    const soundCaptureDir = path.join(sessionRootDir, 'sound_capture');

    await Promise.all([
      fs.promises.mkdir(sessionRootDir, { recursive: true }),
      fs.promises.mkdir(tactileSessionDir, { recursive: true }),
      fs.promises.mkdir(viveSessionDir, { recursive: true }),
      fs.promises.mkdir(coreTrackerSessionDir, { recursive: true }),
      fs.promises.mkdir(manusSessionDir, { recursive: true }),
      fs.promises.mkdir(soundCaptureDir, { recursive: true })
    ]);

    const tactileRecorders = {
      left: new JsonlRecorder({ filePath: path.join(tactileSessionDir, 'left.jsonl') }),
      right: new JsonlRecorder({ filePath: path.join(tactileSessionDir, 'right.jsonl') })
    };
    const viveRawRecorder = new JsonlRecorder({ filePath: path.join(viveSessionDir, 'vive_raw.jsonl') });
    const coreTrackerRecorder = new JsonlRecorder({ filePath: path.join(coreTrackerSessionDir, 'core_tracker.jsonl') });
    const manusRecorder = new JsonlRecorder({ filePath: path.join(manusSessionDir, 'manus_raw.jsonl') });

    await Promise.all([
      tactileRecorders.left.initialize(),
      tactileRecorders.right.initialize(),
      viveRawRecorder.initialize(),
      coreTrackerRecorder.initialize(),
      manusRecorder.initialize()
    ]);

    return {
      sessionId,
      sessionRootDir,
      blockId: directMode && state.activeBlock ? state.activeBlock.blockId : null,
      blockRootDir: directMode && state.activeBlock ? state.activeBlock.blockRootDir : null,
      startedAtMs: Math.round(resolvedCaptureAnchorUnixMs),
      captureAnchorUnixMs: resolvedCaptureAnchorUnixMs,
      captureAnchorIso: typeof captureAnchorIso === 'string' && captureAnchorIso
        ? captureAnchorIso
        : new Date(resolvedCaptureAnchorUnixMs).toISOString(),
      monotonicOriginNs: process.hrtime.bigint() - captureAnchorDeltaNs,
      frameCounts: {
        tactile: { left: 0, right: 0 },
        viveRaw: 0,
        coreTracker: 0,
        manus: 0,
        audio: 0
      },
      tactileRecorders,
      viveRawRecorder,
      coreTrackerRecorder,
      manusRecorder,
      paths: {
        recordingSessionMeta: path.join(sessionRootDir, RECORDING_SESSION_META_FILE_NAME),
        tactile: {
          left: path.join(tactileSessionDir, 'left.jsonl'),
          right: path.join(tactileSessionDir, 'right.jsonl')
        },
        vive: path.join(viveSessionDir, 'vive_raw.jsonl'),
        viveRaw: path.join(viveSessionDir, 'vive_raw.jsonl'),
        coreTracker: path.join(coreTrackerSessionDir, 'core_tracker.jsonl'),
        manus: path.join(manusSessionDir, 'manus_raw.jsonl'),
        soundCaptureDir,
        audioCapture: null,
        audioCaptureMetadata: null
      }
    };
  }

  function findSessionById(sessionId) {
    if (!sessionId || typeof sessionId !== 'string') {
      return null;
    }

    if (state.activeSession && state.activeSession.sessionId === sessionId) {
      return state.activeSession;
    }

    if (state.lastCompletedSessionRecord && state.lastCompletedSessionRecord.sessionId === sessionId) {
      return state.lastCompletedSessionRecord;
    }

    return null;
  }

  async function saveAudioCapture({
    sessionId,
    audioBuffer,
    fileExtension = 'webm',
    mimeType = 'application/octet-stream',
    requestedSampleRate = 48000,
    actualSampleRate = 48000,
    channelCount = 1,
    captureStartUnixMs,
    captureStopUnixMs,
    captureStartIso,
    captureStopIso,
    wallClockStopUnixMs,
    wallClockStopIso,
    recorderType = 'MediaRecorder',
    durationMs = 0,
    sampleCount = 0,
    byteLength = 0,
    backsoundProfile = {}
  }) {
    const session = findSessionById(sessionId);

    if (!session) {
      throw new Error(`未找到可写入音频的录制会话: ${sessionId || 'unknown'}`);
    }

    const sanitizedExtension = typeof fileExtension === 'string' && /^[a-z0-9]+$/i.test(fileExtension)
      ? fileExtension.toLowerCase()
      : 'webm';
    const audioFilePath = path.join(session.paths.soundCaptureDir, `microphone_capture.${sanitizedExtension}`);
    const metadataFilePath = path.join(session.paths.soundCaptureDir, 'capture_meta.json');
    const startTimestamp = buildPcTimestampFromUnixMs(session, captureStartUnixMs, captureStartIso);
    const stopTimestamp = buildPcTimestampFromUnixMs(session, captureStopUnixMs, captureStopIso);
    const resolvedActualSampleRate = Number.isFinite(actualSampleRate) && actualSampleRate > 0
      ? actualSampleRate
      : requestedSampleRate;
    const resolvedSampleCount = Number.isFinite(sampleCount) && sampleCount >= 0
      ? Math.round(sampleCount)
      : 0;
    const sampleClockDurationMs = resolvedActualSampleRate > 0 && resolvedSampleCount > 0
      ? (resolvedSampleCount / resolvedActualSampleRate) * 1000
      : undefined;
    const resolvedDurationMs = Number.isFinite(sampleClockDurationMs)
      ? sampleClockDurationMs
      : (
        Number.isFinite(durationMs) && durationMs >= 0
          ? durationMs
          : Math.max(0, stopTimestamp.pcArrivalUnixMs - startTimestamp.pcArrivalUnixMs)
      );
    const nsPerSample = resolvedActualSampleRate > 0 ? 1e9 / resolvedActualSampleRate : 0;
    const firstSamplePcArrivalUnixNs = Math.round(startTimestamp.pcArrivalUnixMs * 1e6);
    const firstSamplePcArrivalMonotonicNs = Math.round(startTimestamp.pcArrivalMonotonicNs);
    const lastSampleOffsetNs = resolvedSampleCount > 0
      ? Math.round(((resolvedSampleCount - 1) * 1e9) / resolvedActualSampleRate)
      : 0;
    const lastSamplePcArrivalUnixNs = firstSamplePcArrivalUnixNs + lastSampleOffsetNs;
    const lastSamplePcArrivalMonotonicNs = firstSamplePcArrivalMonotonicNs + lastSampleOffsetNs;
    const resolvedWallClockStopUnixMs = Number.isFinite(wallClockStopUnixMs)
      ? wallClockStopUnixMs
      : stopTimestamp.pcArrivalUnixMs;
    const resolvedWallClockStopIso = typeof wallClockStopIso === 'string' && wallClockStopIso
      ? wallClockStopIso
      : new Date(resolvedWallClockStopUnixMs).toISOString();
    const resolvedBacksoundProfile = normalizeBacksoundProfile(backsoundProfile);
    const timingModel = {
      model: 'sample_clock_v1',
      pcClock: 'performance.timeOrigin + performance.now',
      firstSamplePcArrivalMonotonicNs: stringifyMonotonicNs(startTimestamp.pcArrivalMonotonicNs),
      firstSamplePcArrivalUnixMs: startTimestamp.pcArrivalUnixMs,
      firstSamplePcArrivalUnixNs: firstSamplePcArrivalUnixNs.toString(),
      lastSamplePcArrivalMonotonicNs: stringifyMonotonicNs(lastSamplePcArrivalMonotonicNs),
      lastSamplePcArrivalUnixNs: lastSamplePcArrivalUnixNs.toString(),
      sampleRateHz: resolvedActualSampleRate,
      nsPerSample,
      samplePeriodNs: Math.round(nsPerSample),
      channelCount: Number.isFinite(channelCount) && channelCount > 0 ? channelCount : 1,
      durationMs: resolvedDurationMs,
      sampleCount: resolvedSampleCount,
      estimatedSampleCount: resolvedSampleCount || (
        resolvedActualSampleRate > 0
          ? Math.max(0, Math.round((resolvedDurationMs / 1000) * resolvedActualSampleRate))
          : 0
      )
    };

    await Promise.all([
      ensureParentDir(audioFilePath),
      ensureParentDir(metadataFilePath)
    ]);

    await fs.promises.writeFile(audioFilePath, audioBuffer);
    await fs.promises.writeFile(metadataFilePath, JSON.stringify({
      sessionId: session.sessionId,
      format: {
        mimeType,
        fileExtension: sanitizedExtension,
        requestedSampleRate,
        actualSampleRate: resolvedActualSampleRate,
        channelCount: timingModel.channelCount,
        recorderType,
        byteLength: Number.isFinite(byteLength) && byteLength >= 0 ? byteLength : audioBuffer.length
      },
      captureStart: {
        pcArrivalMonotonicNs: stringifyMonotonicNs(startTimestamp.pcArrivalMonotonicNs),
        pcArrivalUnixMs: startTimestamp.pcArrivalUnixMs,
        pcArrivalIso: startTimestamp.pcArrivalIso
      },
      captureStop: {
        pcArrivalMonotonicNs: stringifyMonotonicNs(stopTimestamp.pcArrivalMonotonicNs),
        pcArrivalUnixMs: stopTimestamp.pcArrivalUnixMs,
        pcArrivalIso: stopTimestamp.pcArrivalIso
      },
      timingModel,
      backsoundProfile: resolvedBacksoundProfile,
      diagnostics: {
        timingSource: 'first_web_audio_pcm_chunk',
        wallClockStop: {
          pcArrivalUnixMs: resolvedWallClockStopUnixMs,
          pcArrivalIso: resolvedWallClockStopIso
        },
        sampleClockDurationMs: resolvedDurationMs,
        wallClockDurationMs: Math.max(0, resolvedWallClockStopUnixMs - startTimestamp.pcArrivalUnixMs),
        wallClockMinusSampleClockDurationMs: Math.max(0, resolvedWallClockStopUnixMs - startTimestamp.pcArrivalUnixMs) - resolvedDurationMs,
        receivedDurationHeaderMs: Number.isFinite(durationMs) ? durationMs : null,
        receivedSampleCount: resolvedSampleCount,
        firstSampleTimestampIsEstimated: true,
        sampleIndexToPcTimeFormula: 'pc_time_ns = firstSamplePcArrivalMonotonicNs + sampleIndex * nsPerSample'
      },
      sessionAnchor: {
        pcArrivalMonotonicNs: '0',
        pcArrivalUnixMs: session.captureAnchorUnixMs,
        pcArrivalIso: session.captureAnchorIso
      }
    }, null, 2));

    session.paths.audioCapture = audioFilePath;
    session.paths.audioCaptureMetadata = metadataFilePath;
    session.frameCounts.audio = 1;

    if (state.activeSession && state.activeSession.sessionId === session.sessionId) {
      emitStatus();
    }

    if (state.lastCompletedSessionRecord && state.lastCompletedSessionRecord.sessionId === session.sessionId) {
      state.lastCompletedSession = getSessionSummary(session);
    }

    return {
      sessionId: session.sessionId,
      audioPath: path.relative(repoRoot, audioFilePath).replace(/\\/g, '/'),
      metadataPath: path.relative(repoRoot, metadataFilePath).replace(/\\/g, '/')
    };
  }

  function appendRawTactileFrame(frame) {
    const session = state.activeSession;
    if (!session || state.status !== 'recording') {
      return false;
    }

    const handKey = normalizeHandKey(frame?.device);
    if (!handKey) {
      return false;
    }

    const pcTimestamp = resolvePcTimestamp(session, frame);
    const pressureData = clonePressureData(frame.pressureData || frame.pressure);

    session.tactileRecorders[handKey].appendRecord({
      pcArrivalMonotonicNs: stringifyMonotonicNs(pcTimestamp.pcArrivalMonotonicNs),
      pcArrivalUnixMs: pcTimestamp.pcArrivalUnixMs,
      pcArrivalIso: pcTimestamp.pcArrivalIso,
      serviceArrivalTimestampMs: resolveNumericTimestamp(frame.arrivalTimestampMs, frame.timestamp),
      sourceTimestampMs: resolveNumericTimestamp(frame.sourceTimestampMs, frame.timestamp, pcTimestamp.pcArrivalUnixMs),
      sourceSequence: Number.isFinite(frame.sourceSequence) ? frame.sourceSequence : -1,
      sensorType: Number.isFinite(frame.sensorType) ? frame.sensorType : -1,
      device: frame.device || null,
      hand: handKey,
      pressureData
    });
    session.frameCounts.tactile[handKey] += 1;
    return true;
  }

  function appendRawManusFrame(data) {
    const session = state.activeSession;
    if (!session || state.status !== 'recording' || !data || !data.hand) {
      return false;
    }

    const pcTimestamp = resolvePcTimestamp(session, data);
    session.manusRecorder.appendRecord({
      pcArrivalMonotonicNs: stringifyMonotonicNs(pcTimestamp.pcArrivalMonotonicNs),
      pcArrivalUnixMs: pcTimestamp.pcArrivalUnixMs,
      pcArrivalIso: pcTimestamp.pcArrivalIso,
      serviceArrivalTimestampMs: resolveNumericTimestamp(data.arrivalTimestampMs, data.timestamp),
      sourceTimestampMs: resolveNumericTimestamp(data.timestamp, pcTimestamp.pcArrivalUnixMs),
      sourceTimestampNs: data.sourceTimestampNs,
      sourcePublishTimeNs: data.sourcePublishTimeNs,
      source: typeof data.source === 'string' ? data.source : 'manus',
      coordinateFrame: typeof data.coordinateFrame === 'string' ? data.coordinateFrame : undefined,
      skeletonType: typeof data.skeletonType === 'string' ? data.skeletonType : undefined,
      skeletonId: Number.isFinite(data.skeletonId) ? data.skeletonId : undefined,
      hand: data.hand,
      gloveId: data.gloveId,
      bones: Array.isArray(data.bones) ? data.bones : []
    });
    session.frameCounts.manus += 1;
    return true;
  }

  function appendTrackerFrame({ recorder, countKey, data, defaultSource, defaultCoordinateFrame }) {
    const session = state.activeSession;
    if (!session || state.status !== 'recording' || !recorder || !data || !data.role) {
      return false;
    }

    const rawArrivalUnixMs = resolveNumericTimestamp(data.arrivalTimestampMs);
    const pcTimestamp = rawArrivalUnixMs > 0
      ? buildPcTimestampFromUnixMs(session, rawArrivalUnixMs, data.pcArrivalIso)
      : resolvePcTimestamp(session, data);
    const sourceTimestampMs = resolveNumericTimestamp(
      data.sourceTimestampMs,
      data.timestamp_ms,
      Number.isFinite(data.timestamp) && data.timestamp > 0 && data.timestamp < 1e12 ? Math.round(data.timestamp * 1000) : undefined,
      Number.isFinite(data.timestamp) ? Math.round(data.timestamp) : undefined,
      pcTimestamp.pcArrivalUnixMs
    );

    recorder.appendRecord({
      pcArrivalMonotonicNs: stringifyMonotonicNs(pcTimestamp.pcArrivalMonotonicNs),
      pcArrivalUnixMs: pcTimestamp.pcArrivalUnixMs,
      pcArrivalIso: pcTimestamp.pcArrivalIso,
      serviceArrivalTimestampMs: resolveNumericTimestamp(data.arrivalTimestampMs, data.timestamp_ms, data.timestamp),
      sourceTimestampMs,
      source: typeof data.source === 'string' ? data.source : defaultSource,
      role: data.role,
      originalRole: typeof data.originalRole === 'string' ? data.originalRole : undefined,
      gloveId: data.gloveId,
      coordinateFrame: typeof data.coordinateFrame === 'string' ? data.coordinateFrame : defaultCoordinateFrame,
      calibration: typeof data.calibration === 'string' ? data.calibration : undefined,
      pipeline: typeof data.pipeline === 'string' ? data.pipeline : undefined,
      trackerType: typeof data.trackerType === 'string' ? data.trackerType : undefined,
      trackerTypeId: Number.isFinite(data.trackerTypeId) ? data.trackerTypeId : undefined,
      trackerId: typeof data.trackerId === 'string' ? data.trackerId : undefined,
      userId: Number.isFinite(data.userId) ? data.userId : undefined,
      isHmd: typeof data.isHmd === 'boolean' ? data.isHmd : undefined,
      quality: typeof data.quality === 'string' ? data.quality : undefined,
      qualityId: Number.isFinite(data.qualityId) ? data.qualityId : undefined,
      sourceTimestampNs: data.sourceTimestampNs,
      sourcePublishTimeNs: data.sourcePublishTimeNs,
      derivedFrom: typeof data.derivedFrom === 'string' ? data.derivedFrom : undefined,
      position: data.position || {},
      rotation: data.rotation || data.orientation || {},
      orientation: data.orientation || {}
    });
    session.frameCounts[countKey] += 1;
    return true;
  }

  function appendRawViveFrame(data) {
    const session = state.activeSession;
    return appendTrackerFrame({
      recorder: session?.viveRawRecorder,
      countKey: 'viveRaw',
      data,
      defaultSource: 'vive_tracker_raw',
      defaultCoordinateFrame: 'openxr_stage'
    });
  }

  function appendCoreTrackerFrame(data) {
    const session = state.activeSession;
    return appendTrackerFrame({
      recorder: session?.coreTrackerRecorder,
      countKey: 'coreTracker',
      data,
      defaultSource: 'manus_core',
      defaultCoordinateFrame: 'manus_core_unity_world'
    });
  }

  async function finalizeSession(session) {
    await Promise.all([
      session.tactileRecorders.left.close(),
      session.tactileRecorders.right.close(),
      session.viveRawRecorder.close(),
      session.coreTrackerRecorder.close(),
      session.manusRecorder.close()
    ]);
  }

  async function readRecordingSessionMeta(session) {
    const metaPath = session.paths.recordingSessionMeta
      || path.join(session.sessionRootDir, RECORDING_SESSION_META_FILE_NAME);
    try {
      const text = await fs.promises.readFile(metaPath, 'utf8');
      const payload = JSON.parse(text);
      return payload && typeof payload === 'object' ? payload : null;
    } catch (error) {
      if (error && error.code === 'ENOENT') {
        return null;
      }
      throw error;
    }
  }

  async function writeFailedRecordingSessionMeta(session, {
    failReasonCode = '',
    failReason = ''
  } = {}) {
    const failedAtIso = new Date().toISOString();
    const metaPath = session.paths.recordingSessionMeta
      || path.join(session.sessionRootDir, RECORDING_SESSION_META_FILE_NAME);
    const payload = {
      sessionId: session.sessionId,
      status: 'failed',
      fail: true,
      failed: true,
      failReasonCode: failReasonCode || 'operation_failed',
      failReason: failReason || 'operator clicked 操作fail',
      failedAtIso,
      startedAtMs: session.startedAtMs,
      captureAnchorUnixMs: session.captureAnchorUnixMs,
      captureAnchorIso: session.captureAnchorIso,
      frameCounts: {
        tactile: { ...session.frameCounts.tactile },
        viveRaw: session.frameCounts.viveRaw,
        coreTracker: session.frameCounts.coreTracker,
        manus: session.frameCounts.manus,
        audio: session.frameCounts.audio
      }
    };

    await fs.promises.writeFile(metaPath, `${JSON.stringify(payload, null, 2)}\n`, 'utf8');
    session.recordingSessionMeta = payload;
    return payload;
  }

  async function stopInternal({ preserveError = false } = {}) {
    if (state.stopPromise) {
      return state.stopPromise;
    }

    state.stopPromise = (async () => {
      const session = state.activeSession;

      if (!session) {
        state.status = 'idle';
        if (!preserveError) {
          state.lastError = null;
        }
        emitStatus();
        return getStatus();
      }

      state.status = 'stopping';
      emitStatus();

      await finalizeSession(session);
      if (state.activeBlock && session.blockId === state.activeBlock.blockId) {
        state.activeBlock.collectedSessionCount += 1;
        state.activeBlock.successfulSessionCount += 1;
      }
      state.lastCompletedSessionRecord = session;
      state.lastCompletedSession = getSessionSummary(session);
      state.activeSession = null;
      state.status = 'idle';
      if (!preserveError) {
        state.lastError = null;
      }
      emitStatus();
      return getStatus();
    })();

    try {
      return await state.stopPromise;
    } finally {
      state.stopPromise = null;
    }
  }

  async function start(options = {}) {
    if (state.status !== 'idle') {
      return getStatus();
    }

    state.status = 'starting';
    state.lastError = null;
    emitStatus();

    try {
      const session = await createSession(options);
      state.activeSession = session;
      state.status = 'recording';
      emitStatus();
      return getStatus();
    } catch (error) {
      state.status = 'idle';
      state.activeSession = null;
      state.lastError = error.message;
      emitStatus();
      throw error;
    }
  }

  async function stop() {
    return stopInternal({ preserveError: false });
  }

  async function failLastCompletedSession({
    failReasonCode = 'operation_failed',
    failReason = 'operator clicked 操作fail'
  } = {}) {
    if (state.status !== 'idle' || state.activeSession || state.stopPromise) {
      throw new Error('当前正在采集中，无法标记上一条 failed');
    }

    const session = state.lastCompletedSessionRecord;
    if (!session) {
      throw new Error('本轮还没有可标记的上一条采集');
    }

    const existingMeta = session.recordingSessionMeta || await readRecordingSessionMeta(session);
    if (existingMeta && (existingMeta.fail || existingMeta.failed)) {
      session.recordingSessionMeta = existingMeta;
      state.lastCompletedSession = getSessionSummary(session);
      throw new Error('上一条采集已经标记为 failed');
    }

    const normalizedFailReasonCode = typeof failReasonCode === 'string' && failReasonCode
      ? failReasonCode
      : 'operation_failed';
    await writeFailedRecordingSessionMeta(session, {
      failReasonCode: normalizedFailReasonCode,
      failReason: typeof failReason === 'string' && failReason
        ? failReason
        : 'operator clicked 操作fail'
    });
    if (state.activeBlock && session.blockId === state.activeBlock.blockId) {
      state.activeBlock.successfulSessionCount = Math.max(0, state.activeBlock.successfulSessionCount - 1);
      if (normalizedFailReasonCode === 'other_failed') {
        state.activeBlock.otherFailedSessionCount += 1;
      } else {
        state.activeBlock.operationFailedSessionCount += 1;
      }
      state.activeBlock.manualFailedSessionCount += 1;
    }
    state.lastCompletedSession = getSessionSummary(session);
    emitStatus();
    return getStatus();
  }

  function updateTactileFrame(frameOrHandKey, maybeFrame) {
    if (typeof frameOrHandKey === 'string' && maybeFrame && typeof maybeFrame === 'object') {
      const handKey = frameOrHandKey === 'left' || frameOrHandKey === 'right'
        ? frameOrHandKey
        : normalizeHandKey(frameOrHandKey);
      const deviceName = handKey === 'left'
        ? tactileConfigs.left.deviceName
        : (handKey === 'right' ? tactileConfigs.right.deviceName : frameOrHandKey);

      return appendRawTactileFrame({
        ...maybeFrame,
        device: deviceName
      });
    }

    return appendRawTactileFrame(frameOrHandKey);
  }

  function updateManusFrame(frame) {
    return appendRawManusFrame(frame);
  }

  function updateViveFrame(frame) {
    return appendRawViveFrame(frame);
  }

  function updateCoreTrackerFrame(frame) {
    return appendCoreTrackerFrame(frame);
  }

  return {
    getStatus,
    prepareWorkspace: prepareRawWorkspaceForNewRound,
    start,
    stop,
    appendRawTactileFrame,
    appendRawManusFrame,
    appendRawViveFrame,
    appendCoreTrackerFrame,
    saveAudioCapture,
    failLastCompletedSession,
    updateTactileFrame,
    updateManusFrame,
    updateViveFrame,
    updateCoreTrackerFrame
  };
}

module.exports = {
  createRecordingSessionManager
};
