/**
 * 数据回放 HTTP API
 *
 * 同时识别原始会话（offline_align/data_raw/data_raw_*）与
 * 处理后会话（data/data_*），按请求返回会话列表、触觉 / Manus / Vive
 * 数据帧、DJI 视频帧（MCAP）与时间轴索引，供回放页 replay.js 使用。
 */
const fs = require('fs');
const path = require('path');
const { filterAuthoritativeTrackerRecords } = require('./tracker-utils');

const DJI_CAMERA_FILES = {
  head: {
    label: '头部相机',
    rawVideo: 'dji_head_raw.MP4',
    timeline: 'dji_head_frame_timestamps.jsonl',
    masterTimeline: 'dji_head_frame_timestamps_master_timeline.jsonl'
  },
  left: {
    label: '左手腕相机',
    rawVideo: 'dji_left_raw.MP4',
    timeline: 'dji_left_frame_timestamps.jsonl',
    masterTimeline: 'dji_left_frame_timestamps_master_timeline.jsonl'
  },
  right: {
    label: '右手腕相机',
    rawVideo: 'dji_right_raw.MP4',
    timeline: 'dji_right_frame_timestamps.jsonl',
    masterTimeline: 'dji_right_frame_timestamps_master_timeline.jsonl'
  }
};

const PROCESSED_DJI_CAMERA_FILES = {
  head: {
    relativeDir: ['raw', 'ego_dji', 'ego_camera_head'],
    video: 'dji_head.mp4',
    frameColumn: 'dji_head_frame_index',
    sourceColumn: 'dji_head_source_pc_monotonic_ns',
    snapColumn: 'dji_head_snap_error_ns'
  },
  left: {
    relativeDir: ['raw', 'ego_dji', 'ego_camera_left'],
    video: 'dji_left.mp4',
    frameColumn: 'dji_left_frame_index',
    sourceColumn: 'dji_left_source_pc_monotonic_ns',
    snapColumn: 'dji_left_snap_error_ns'
  },
  right: {
    relativeDir: ['raw', 'ego_dji', 'ego_camera_right'],
    video: 'dji_right.mp4',
    frameColumn: 'dji_right_frame_index',
    sourceColumn: 'dji_right_source_pc_monotonic_ns',
    snapColumn: 'dji_right_snap_error_ns'
  }
};

const SESSION_FORMATS = {
  RAW_CAPTURE: 'raw_capture',
  PROCESSED_EXPORT: 'processed_export'
};

const PROCESSED_VIVE_TRACKER_FILES = [
  'vive_tracker_manus.jsonl',
  'vive_tracker_raw.jsonl'
];

let h5wasmPromise = null;

async function getH5Wasm() {
  if (!h5wasmPromise) {
    h5wasmPromise = import('h5wasm/node').then(async (module) => {
      await module.ready;
      return module;
    });
  }
  return h5wasmPromise;
}

function asyncRoute(handler) {
  return (req, res) => {
    Promise.resolve(handler(req, res)).catch((error) => {
      res.status(error.statusCode || 500).json({
        ok: false,
        error: error.message || '回放 API 失败'
      });
    });
  };
}

function httpError(statusCode, message) {
  const error = new Error(message);
  error.statusCode = statusCode;
  return error;
}

function isPathInside(parentDir, childPath) {
  const relative = path.relative(parentDir, childPath);
  return relative === '' || (!relative.startsWith('..') && !path.isAbsolute(relative));
}

async function pathExists(filePath) {
  try {
    await fs.promises.access(filePath, fs.constants.F_OK);
    return true;
  } catch (_) {
    return false;
  }
}

async function findCaseInsensitiveFile(directory, targetName) {
  if (!await pathExists(directory)) {
    return null;
  }

  const entries = await fs.promises.readdir(directory, { withFileTypes: true });
  const targetLower = targetName.toLowerCase();
  const match = entries.find((entry) => entry.isFile() && entry.name.toLowerCase() === targetLower);
  return match ? path.join(directory, match.name) : null;
}

async function findFirstFileByPrefix(directory, prefix) {
  if (!await pathExists(directory)) {
    return null;
  }

  const entries = await fs.promises.readdir(directory, { withFileTypes: true });
  const match = entries.find((entry) => entry.isFile() && entry.name.startsWith(prefix));
  return match ? path.join(directory, match.name) : null;
}

function parseSessionStartedAt(sessionId) {
  const match = /^data_raw_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})_(\d{3})$/.exec(sessionId);
  if (!match) {
    return null;
  }

  const [, year, month, day, hour, minute, second, ms] = match;
  const date = new Date(
    Number.parseInt(year, 10),
    Number.parseInt(month, 10) - 1,
    Number.parseInt(day, 10),
    Number.parseInt(hour, 10),
    Number.parseInt(minute, 10),
    Number.parseInt(second, 10),
    Number.parseInt(ms, 10)
  );
  return Number.isNaN(date.getTime()) ? null : date;
}

function parseNumber(...candidates) {
  for (const candidate of candidates) {
    if (typeof candidate === 'bigint') {
      return Number(candidate);
    }

    const value = typeof candidate === 'string' && candidate.trim() !== ''
      ? Number.parseFloat(candidate)
      : candidate;
    if (Number.isFinite(value)) {
      return value;
    }
  }

  return Number.NaN;
}

async function readJsonFile(filePath) {
  if (!filePath || !await pathExists(filePath)) {
    return null;
  }

  const text = await fs.promises.readFile(filePath, 'utf8');
  return JSON.parse(text);
}

async function readJsonlFile(filePath) {
  if (!filePath || !await pathExists(filePath)) {
    return [];
  }

  const text = await fs.promises.readFile(filePath, 'utf8');
  const records = [];
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) {
      continue;
    }
    try {
      records.push(JSON.parse(trimmed));
    } catch (_) {
      // Keep replay robust even if one partial line was left by an interrupted recording.
    }
  }
  return records;
}

async function readCsvRows(filePath) {
  if (!filePath || !await pathExists(filePath)) {
    return [];
  }

  const text = await fs.promises.readFile(filePath, 'utf8');
  const lines = text.split(/\r?\n/).filter((line) => line.trim() !== '');
  if (lines.length < 2) {
    return [];
  }

  const headers = lines[0].split(',').map((header) => header.trim());
  const rows = [];
  for (const line of lines.slice(1)) {
    const values = line.split(',');
    const row = {};
    headers.forEach((header, index) => {
      row[header] = values[index] ?? '';
    });
    rows.push(row);
  }
  return rows;
}

async function resolveProcessedViveTrackerFile(sessionDir) {
  const trackingDir = path.join(sessionDir, 'raw', 'tracking');
  for (const fileName of PROCESSED_VIVE_TRACKER_FILES) {
    const filePath = path.join(trackingDir, fileName);
    if (await pathExists(filePath)) {
      return {
        fileName,
        filePath,
        relativePath: `raw/tracking/${fileName}`
      };
    }
  }
  return null;
}

async function detectSessionFormat(sessionDir) {
  const hasRawLayout = await pathExists(path.join(sessionDir, 'manus_raw', 'manus_raw.jsonl'))
    || await pathExists(path.join(sessionDir, 'vive_raw', 'vive_raw.jsonl'))
    || await pathExists(path.join(sessionDir, 'tactile_raw'));
  if (hasRawLayout) {
    return SESSION_FORMATS.RAW_CAPTURE;
  }

  const hasProcessedLayout = await pathExists(path.join(sessionDir, 'raw', 'tracking', 'manus_skeleton_raw.jsonl'))
    || Boolean(await resolveProcessedViveTrackerFile(sessionDir))
    || await pathExists(path.join(sessionDir, 'raw', 'ego_dji'));
  if (hasProcessedLayout) {
    return SESSION_FORMATS.PROCESSED_EXPORT;
  }

  return null;
}

async function readProcessedInfo(sessionDir) {
  const infoPath = path.join(sessionDir, 'raw', 'time_sync', 'info.jsonl');
  return readJsonlFile(infoPath);
}

function findInfoRecord(records, type) {
  return records.find((record) => record && record.type === type) || null;
}

function resolveMaybeAbsolutePath(baseDir, value) {
  if (typeof value !== 'string' || !value.trim()) {
    return null;
  }
  const candidate = value.trim();
  return path.isAbsolute(candidate) ? candidate : path.resolve(baseDir, candidate);
}

async function resolveSessionDir(dataRawRoot, sessionId) {
  const safeName = path.basename(sessionId || '');
  if (!safeName || safeName !== sessionId) {
    throw httpError(400, '非法 sessionId');
  }

  const sessionDir = path.resolve(dataRawRoot, safeName);
  if (!isPathInside(dataRawRoot, sessionDir)) {
    throw httpError(400, '非法 session 路径');
  }

  const stat = await fs.promises.stat(sessionDir).catch(() => null);
  if (!stat || !stat.isDirectory()) {
    throw httpError(404, `未找到录制 session: ${sessionId}`);
  }

  return sessionDir;
}

async function resolveMedia(sessionDir, format = null) {
  const sessionFormat = format || await detectSessionFormat(sessionDir) || SESSION_FORMATS.RAW_CAPTURE;
  const videos = {};

  if (sessionFormat === SESSION_FORMATS.PROCESSED_EXPORT) {
    const syncTimelinePath = path.join(sessionDir, 'raw', 'time_sync', 'sync_master_timeline_60Hz.csv');
    const availableSyncTimelinePath = await pathExists(syncTimelinePath) ? syncTimelinePath : null;

    for (const [role, config] of Object.entries(PROCESSED_DJI_CAMERA_FILES)) {
      const videoDir = path.join(sessionDir, ...config.relativeDir);
      const videoPath = await findCaseInsensitiveFile(videoDir, config.video);
      videos[role] = {
        role,
        label: DJI_CAMERA_FILES[role].label,
        videoPath,
        timelinePath: availableSyncTimelinePath,
        timelineKind: availableSyncTimelinePath ? 'sync_master_csv' : null
      };
    }

    return {
      format: sessionFormat,
      audioPath: null,
      audioMetaPath: null,
      videos
    };
  }

  const djiVideoDir = path.join(sessionDir, 'dji_video');
  const soundCaptureDir = path.join(sessionDir, 'sound_capture');
  const audioPath = await findFirstFileByPrefix(soundCaptureDir, 'microphone_capture.');
  const audioMetaPath = path.join(soundCaptureDir, 'capture_meta.json');

  for (const [role, config] of Object.entries(DJI_CAMERA_FILES)) {
    const videoPath = await findCaseInsensitiveFile(djiVideoDir, config.rawVideo);
    const masterTimelinePath = path.join(djiVideoDir, config.masterTimeline);
    const rawTimelinePath = path.join(djiVideoDir, config.timeline);
    const timelinePath = await pathExists(masterTimelinePath)
      ? masterTimelinePath
      : (await pathExists(rawTimelinePath) ? rawTimelinePath : null);
    videos[role] = {
      role,
      label: config.label,
      videoPath,
      timelinePath,
      timelineKind: timelinePath && path.basename(timelinePath) === config.masterTimeline ? 'master' : 'raw'
    };
  }

  return {
    format: sessionFormat,
    audioPath,
    audioMetaPath: await pathExists(audioMetaPath) ? audioMetaPath : null,
    videos
  };
}

function mediaUrl(sessionId, key) {
  return `/api/replay/session/${encodeURIComponent(sessionId)}/media/${encodeURIComponent(key)}`;
}

async function buildSessionManifest(repoRoot, dataRawRoot, sessionId, sessionDir) {
  const format = await detectSessionFormat(sessionDir) || SESSION_FORMATS.RAW_CAPTURE;
  const media = await resolveMedia(sessionDir, format);
  const captureMeta = await readJsonFile(media.audioMetaPath).catch(() => null);
  const processedInfo = format === SESSION_FORMATS.PROCESSED_EXPORT ? await readProcessedInfo(sessionDir) : [];
  const sourceSession = findInfoRecord(processedInfo, 'source_session');
  const masterTimeline = findInfoRecord(processedInfo, 'master_timeline');
  const sourceSessionId = sourceSession?.sourceSessionId || '';
  const startedAtDate = parseSessionStartedAt(sourceSessionId || sessionId);
  const videos = {};
  const processedTactileLeftPath = path.join(sessionDir, 'raw', 'tactile', 'left_hand', 'left_raw.hdf5');
  const processedTactileRightPath = path.join(sessionDir, 'raw', 'tactile', 'right_hand', 'right_raw.hdf5');
  const processedViveTrackerFile = format === SESSION_FORMATS.PROCESSED_EXPORT
    ? await resolveProcessedViveTrackerFile(sessionDir)
    : null;

  for (const [role, video] of Object.entries(media.videos)) {
    videos[role] = {
      role,
      label: video.label,
      available: Boolean(video.videoPath),
      timelineAvailable: Boolean(video.timelinePath),
      timelineKind: video.timelinePath ? video.timelineKind : null,
      url: video.videoPath ? mediaUrl(sessionId, `${role}-video`) : null
    };
  }

  return {
    sessionId,
    format,
    sourceSessionId,
    directory: path.relative(repoRoot, sessionDir).replace(/\\/g, '/'),
    startedAtMs: startedAtDate ? startedAtDate.getTime() : null,
    startedAtIso: startedAtDate ? startedAtDate.toISOString() : '',
    hasAudio: Boolean(media.audioPath),
    audioUrl: media.audioPath ? mediaUrl(sessionId, 'audio') : null,
    hasAudioMetadata: Boolean(media.audioMetaPath),
    captureAnchorUnixMs: parseNumber(captureMeta?.sessionAnchor?.pcArrivalUnixMs),
    captureAnchorIso: captureMeta?.sessionAnchor?.pcArrivalIso || '',
    masterTimelineSampleRateHz: parseNumber(masterTimeline?.sampleRateHz),
    masterTimelineFrameCount: parseNumber(masterTimeline?.frameCount),
    hasProcessedTactileHdf5: format === SESSION_FORMATS.PROCESSED_EXPORT
      && (await pathExists(processedTactileLeftPath) || await pathExists(processedTactileRightPath)),
    videos,
    paths: format === SESSION_FORMATS.PROCESSED_EXPORT
      ? {
        tactileLeft: 'raw/tactile/left_hand/left_raw.hdf5',
        tactileRight: 'raw/tactile/right_hand/right_raw.hdf5',
        manus: 'raw/tracking/manus_skeleton_raw.jsonl',
        vive: processedViveTrackerFile?.relativePath || 'raw/tracking/vive_tracker_manus.jsonl',
        timeSync: 'raw/time_sync/sync_master_timeline_60Hz.csv'
      }
      : {
        tactileLeft: 'tactile_raw/left.jsonl',
        tactileRight: 'tactile_raw/right.jsonl',
        manus: 'manus_raw/manus_raw.jsonl',
        vive: await pathExists(path.join(sessionDir, 'core_tracker', 'core_tracker.jsonl'))
          ? 'core_tracker/core_tracker.jsonl'
          : 'vive_raw/vive_raw.jsonl',
        viveRaw: 'vive_raw/vive_raw.jsonl',
        coreTracker: 'core_tracker/core_tracker.jsonl',
        soundCapture: 'sound_capture'
      }
  };
}

function normalizeRecordTime(record, anchorUnixMs) {
  const explicitSec = parseNumber(record.t, record.timeSec, record.elapsedSec);
  if (Number.isFinite(explicitSec)) {
    return Math.max(0, explicitSec);
  }

  const pcTimeNs = parseNumber(record.pcTimeNs);
  if (Number.isFinite(pcTimeNs)) {
    return Math.max(0, pcTimeNs / 1e9);
  }

  const monotonicNs = parseNumber(record.pcArrivalMonotonicNs, record.pcMonotonicNs);
  if (Number.isFinite(monotonicNs)) {
    return Math.max(0, monotonicNs / 1e9);
  }

  const unixMs = parseNumber(
    record.pcArrivalUnixMs,
    record.pcUnixMs,
    record.sourceTimestampMs,
    record.serviceArrivalTimestampMs,
    record.timestamp
  );
  if (Number.isFinite(unixMs) && Number.isFinite(anchorUnixMs)) {
    return Math.max(0, (unixMs - anchorUnixMs) / 1000);
  }

  return 0;
}

function normalizeRecords(records, anchorUnixMs, projector = (record) => record) {
  return records
    .map((record, index) => ({
      ...projector(record),
      t: normalizeRecordTime(record, anchorUnixMs),
      index
    }))
    .sort((a, b) => a.t - b.t);
}

function projectTactileRecord(record) {
  return {
    pcArrivalUnixMs: record.pcArrivalUnixMs,
    pcArrivalIso: record.pcArrivalIso,
    serviceArrivalTimestampMs: record.serviceArrivalTimestampMs,
    sourceTimestampMs: record.sourceTimestampMs,
    sourceSequence: record.sourceSequence,
    sensorType: record.sensorType,
    hand: record.hand,
    device: record.device,
    pressureData: Array.isArray(record.pressureData) ? record.pressureData : []
  };
}

function projectManusRecord(record) {
  return {
    frameIndex: record.frameIndex,
    pcTimeNs: record.pcTimeNs,
    pcArrivalUnixMs: record.pcArrivalUnixMs,
    pcArrivalIso: record.pcArrivalIso,
    serviceArrivalTimestampMs: record.serviceArrivalTimestampMs,
    sourceTimestampMs: record.sourceTimestampMs,
    sourceTimestampNs: record.sourceTimestampNs,
    sourcePublishTimeNs: record.sourcePublishTimeNs,
    source: record.source,
    coordinateFrame: record.coordinateFrame,
    skeletonType: record.skeletonType,
    skeletonId: record.skeletonId,
    hand: record.hand,
    gloveId: record.gloveId,
    bones: Array.isArray(record.bones) ? record.bones : []
  };
}

function projectViveRecord(record) {
  return {
    frameIndex: record.frameIndex,
    pcTimeNs: record.pcTimeNs,
    pcArrivalUnixMs: record.pcArrivalUnixMs,
    pcArrivalIso: record.pcArrivalIso,
    serviceArrivalTimestampMs: record.serviceArrivalTimestampMs,
    sourceTimestampMs: record.sourceTimestampMs,
    sourceTimestampNs: record.sourceTimestampNs,
    sourcePublishTimeNs: record.sourcePublishTimeNs,
    source: record.source,
    role: record.role,
    originalRole: record.originalRole,
    gloveId: record.gloveId,
    coordinateFrame: record.coordinateFrame,
    calibration: record.calibration,
    pipeline: record.pipeline,
    trackerType: record.trackerType,
    trackerTypeId: record.trackerTypeId,
    trackerId: record.trackerId,
    userId: record.userId,
    isHmd: record.isHmd,
    quality: record.quality,
    qualityId: record.qualityId,
    derivedFrom: record.derivedFrom,
    position: record.position || {},
    rotation: record.rotation || record.orientation || {},
    orientation: record.orientation || {}
  };
}

function projectDjiRecord(record) {
  return {
    pcTimeNs: record.pcTimeNs,
    pcUnixMs: record.pcUnixMs,
    pcIso: record.pcIso,
    frameIndex: record.frameIndex,
    videoPtsS: record.videoPtsS,
    alignedAudioTimeS: record.alignedAudioTimeS,
    cameraRole: record.cameraRole,
    sourceVideoPath: record.sourceVideoPath,
    masterTickIndex: record.masterTickIndex,
    snapErrorNs: record.snapErrorNs
  };
}

function computeDurationSec(streamGroups, audioMeta) {
  let durationSec = 0;
  for (const records of streamGroups) {
    if (records.length > 0) {
      durationSec = Math.max(durationSec, records[records.length - 1].t);
    }
  }

  const timingModel = audioMeta?.timingModel || {};
  const audioStart = parseNumber(timingModel.firstSamplePcArrivalMonotonicNs);
  const audioDurationMs = parseNumber(timingModel.durationMs);
  if (Number.isFinite(audioStart) && Number.isFinite(audioDurationMs)) {
    durationSec = Math.max(durationSec, audioStart / 1e9 + audioDurationMs / 1000);
  }

  return durationSec;
}

function flattenProcessedManusFrames(frames) {
  const records = [];
  for (const frame of frames) {
    const explicitSec = parseNumber(frame.t);
    const pcTimeNs = parseNumber(frame.pcTimeNs);
    const frameTimeSec = Number.isFinite(explicitSec)
      ? explicitSec
      : (Number.isFinite(pcTimeNs) ? pcTimeNs / 1e9 : undefined);
    for (const [handKey, handRecord] of Object.entries(frame.hands || {})) {
      if (!handRecord || typeof handRecord !== 'object') {
        continue;
      }
      records.push({
        ...handRecord,
        hand: handRecord.hand || handKey,
        frameIndex: frame.frameIndex,
        pcTimeNs: frame.pcTimeNs,
        t: Number.isFinite(frameTimeSec) ? frameTimeSec : undefined
      });
    }
  }
  return records;
}

function flattenProcessedViveFrames(frames) {
  const records = [];
  for (const frame of frames) {
    const explicitSec = parseNumber(frame.t);
    const pcTimeNs = parseNumber(frame.pcTimeNs);
    const frameTimeSec = Number.isFinite(explicitSec)
      ? explicitSec
      : (Number.isFinite(pcTimeNs) ? pcTimeNs / 1e9 : undefined);
    for (const [role, trackerRecord] of Object.entries(frame.roles || {})) {
      if (!trackerRecord || typeof trackerRecord !== 'object') {
        continue;
      }
      records.push({
        ...trackerRecord,
        role: trackerRecord.role || role,
        frameIndex: frame.frameIndex,
        pcTimeNs: frame.pcTimeNs,
        t: Number.isFinite(frameTimeSec) ? frameTimeSec : undefined
      });
    }
  }
  return records;
}

function buildProcessedDjiTimeline(rows, role) {
  const config = PROCESSED_DJI_CAMERA_FILES[role];
  if (!config) {
    return [];
  }

  return rows
    .map((row) => {
      const pcTimeNs = parseNumber(row.pcTimeNs);
      const frameIndex = parseNumber(row[config.frameColumn]);
      if (!Number.isFinite(pcTimeNs) || !Number.isFinite(frameIndex)) {
        return null;
      }

      return {
        t: pcTimeNs / 1e9,
        pcTimeNs,
        frameIndex,
        // Processed MP4s are exported on the master timeline; CSV frameIndex is the source DJI frame.
        videoPtsS: pcTimeNs / 1e9,
        alignedAudioTimeS: pcTimeNs / 1e9,
        cameraRole: role,
        masterTickIndex: parseNumber(row.frameIndex),
        sourcePcMonotonicNs: parseNumber(row[config.sourceColumn]),
        snapErrorNs: parseNumber(row[config.snapColumn])
      };
    })
    .filter(Boolean)
    .sort((a, b) => a.t - b.t);
}

function hdf5DatasetArray(file, datasetName) {
  try {
    const dataset = file.get(datasetName);
    return dataset ? dataset.value : null;
  } catch (_) {
    return null;
  }
}

function hdf5DatasetShape(file, datasetName) {
  try {
    const dataset = file.get(datasetName);
    return Array.isArray(dataset?.shape) ? dataset.shape : [];
  } catch (_) {
    return [];
  }
}

async function readProcessedTactileHdf5(filePath, hand) {
  if (!await pathExists(filePath)) {
    return [];
  }

  const h5wasm = await getH5Wasm();
  const file = new h5wasm.File(filePath, 'r');
  try {
    const pcTimeNsValues = hdf5DatasetArray(file, 'pc_time_ns');
    const pressureValues = hdf5DatasetArray(file, 'pressure_data');
    const pressureShape = hdf5DatasetShape(file, 'pressure_data');
    if (!pcTimeNsValues || !pressureValues || pressureShape.length < 2) {
      return [];
    }

    const frameCount = Math.min(Number(pressureShape[0]) || 0, pcTimeNsValues.length || 0);
    const sensorCount = Math.max(1, Math.floor((pressureValues.length || 0) / Math.max(1, frameCount)));
    const frameIndexValues = hdf5DatasetArray(file, 'frame_index');
    const interpolationAlphaValues = hdf5DatasetArray(file, 'interpolation_alpha');
    const isExactValues = hdf5DatasetArray(file, 'is_exact');
    const sourcePrevRawIndexValues = hdf5DatasetArray(file, 'source_prev_raw_index');
    const sourceNextRawIndexValues = hdf5DatasetArray(file, 'source_next_raw_index');
    const sourcePrevPcMonotonicNsValues = hdf5DatasetArray(file, 'source_prev_pc_monotonic_ns');
    const sourceNextPcMonotonicNsValues = hdf5DatasetArray(file, 'source_next_pc_monotonic_ns');
    const records = [];

    for (let index = 0; index < frameCount; index++) {
      const pcTimeNs = parseNumber(pcTimeNsValues[index]);
      const offset = index * sensorCount;
      records.push({
        index,
        t: Number.isFinite(pcTimeNs) ? pcTimeNs / 1e9 : index / 60,
        pcTimeNs,
        hand,
        sourceSequence: parseNumber(frameIndexValues?.[index], index),
        frameIndex: parseNumber(frameIndexValues?.[index], index),
        interpolationAlpha: parseNumber(interpolationAlphaValues?.[index]),
        isExact: Boolean(parseNumber(isExactValues?.[index])),
        sourcePrevRawIndex: parseNumber(sourcePrevRawIndexValues?.[index]),
        sourceNextRawIndex: parseNumber(sourceNextRawIndexValues?.[index]),
        sourcePrevPcMonotonicNs: parseNumber(sourcePrevPcMonotonicNsValues?.[index]),
        sourceNextPcMonotonicNs: parseNumber(sourceNextPcMonotonicNsValues?.[index]),
        pressureData: Array.from(pressureValues.slice(offset, offset + sensorCount))
      });
    }

    return records.sort((a, b) => a.t - b.t);
  } finally {
    file.close();
  }
}

async function buildRawReplayData(repoRoot, dataRawRoot, sessionId, sessionDir, media, manifest, audioMeta) {
  const anchorUnixMs = Number.isFinite(manifest.captureAnchorUnixMs)
    ? manifest.captureAnchorUnixMs
    : manifest.startedAtMs;

  const tactileLeft = normalizeRecords(
    await readJsonlFile(path.join(sessionDir, 'tactile_raw', 'left.jsonl')),
    anchorUnixMs,
    projectTactileRecord
  );
  const tactileRight = normalizeRecords(
    await readJsonlFile(path.join(sessionDir, 'tactile_raw', 'right.jsonl')),
    anchorUnixMs,
    projectTactileRecord
  );
  const manus = normalizeRecords(
    await readJsonlFile(path.join(sessionDir, 'manus_raw', 'manus_raw.jsonl')),
    anchorUnixMs,
    projectManusRecord
  );
  const coreTrackerPath = path.join(sessionDir, 'core_tracker', 'core_tracker.jsonl');
  const coreTrackerRecords = await pathExists(coreTrackerPath)
    ? await readJsonlFile(coreTrackerPath)
    : [];
  const vive = normalizeRecords(
    filterAuthoritativeTrackerRecords(coreTrackerRecords),
    anchorUnixMs,
    projectViveRecord
  );
  const viveRaw = [];
  const dji = {};

  for (const [role, video] of Object.entries(media.videos)) {
    dji[role] = {
      role,
      label: video.label,
      videoUrl: video.videoPath ? mediaUrl(sessionId, `${role}-video`) : null,
      timelineKind: video.timelinePath ? video.timelineKind : null,
      timeline: normalizeRecords(await readJsonlFile(video.timelinePath), anchorUnixMs, projectDjiRecord)
    };
  }

  return { tactileLeft, tactileRight, manus, vive, viveRaw, dji };
}

async function buildProcessedReplayData(sessionId, sessionDir, media) {
  const processedInfo = await readProcessedInfo(sessionDir);
  const sourceSession = findInfoRecord(processedInfo, 'source_session');
  const masterTimeline = findInfoRecord(processedInfo, 'master_timeline');
  const sourceSessionDir = resolveMaybeAbsolutePath(sessionDir, sourceSession?.sourceSessionDir);
  const sourceCoreTrackerPath = sourceSessionDir ? path.join(sourceSessionDir, 'core_tracker', 'core_tracker.jsonl') : null;
  const tick1Ns = parseNumber(masterTimeline?.tick1Ns);

  const tactileLeft = await readProcessedTactileHdf5(
    path.join(sessionDir, 'raw', 'tactile', 'left_hand', 'left_raw.hdf5'),
    'left'
  );
  const tactileRight = await readProcessedTactileHdf5(
    path.join(sessionDir, 'raw', 'tactile', 'right_hand', 'right_raw.hdf5'),
    'right'
  );
  const manus = normalizeRecords(
    flattenProcessedManusFrames(await readJsonlFile(path.join(sessionDir, 'raw', 'tracking', 'manus_skeleton_raw.jsonl'))),
    null,
    projectManusRecord
  );
  const sourceCoreTrackerRecords = sourceCoreTrackerPath && await pathExists(sourceCoreTrackerPath)
    ? filterAuthoritativeTrackerRecords(await readJsonlFile(sourceCoreTrackerPath))
    : [];
  const processedViveTrackerFile = await resolveProcessedViveTrackerFile(sessionDir);
  const processedViveRecords = flattenProcessedViveFrames(
    await readJsonlFile(processedViveTrackerFile?.filePath)
  );
  const sourceViveRecords = sourceCoreTrackerRecords.length > 0 && Number.isFinite(tick1Ns)
    ? sourceCoreTrackerRecords.map((record) => {
      const pcArrivalMonotonicNs = parseNumber(record.pcArrivalMonotonicNs, record.pcMonotonicNs);
      const pcTimeNs = Number.isFinite(pcArrivalMonotonicNs) ? pcArrivalMonotonicNs - tick1Ns : Number.NaN;
      return {
        ...record,
        pcTimeNs,
        t: Number.isFinite(pcTimeNs) ? pcTimeNs / 1e9 : undefined
      };
    })
    : [];
  const viveSourceRecords = processedViveRecords.length > 0
    ? filterAuthoritativeTrackerRecords(processedViveRecords)
    : sourceViveRecords;
  const vive = normalizeRecords(viveSourceRecords, null, projectViveRecord);
  const syncRows = await readCsvRows(path.join(sessionDir, 'raw', 'time_sync', 'sync_master_timeline_60Hz.csv'));
  const dji = {};

  for (const [role, video] of Object.entries(media.videos)) {
    dji[role] = {
      role,
      label: video.label,
      videoUrl: video.videoPath ? mediaUrl(sessionId, `${role}-video`) : null,
      timelineKind: video.timelinePath ? video.timelineKind : null,
      timeline: buildProcessedDjiTimeline(syncRows, role)
    };
  }

  return {
    tactileLeft,
    tactileRight,
    manus,
    vive,
    dji
  };
}

async function buildReplayData(repoRoot, dataRawRoot, sessionId, sessionDir) {
  const format = await detectSessionFormat(sessionDir) || SESSION_FORMATS.RAW_CAPTURE;
  const media = await resolveMedia(sessionDir, format);
  const audioMeta = await readJsonFile(media.audioMetaPath).catch(() => null);
  const manifest = await buildSessionManifest(repoRoot, dataRawRoot, sessionId, sessionDir);
  const streams = format === SESSION_FORMATS.PROCESSED_EXPORT
    ? await buildProcessedReplayData(sessionId, sessionDir, media)
    : await buildRawReplayData(repoRoot, dataRawRoot, sessionId, sessionDir, media, manifest, audioMeta);

  const { tactileLeft, tactileRight, manus, vive, viveRaw = [], dji } = streams;

  const streamGroups = [
    tactileLeft,
    tactileRight,
    manus,
    vive,
    ...Object.values(dji).map((entry) => entry.timeline)
  ];
  const durationSec = computeDurationSec(streamGroups, audioMeta);

  return {
    ok: true,
    manifest,
    durationSec,
    streams: {
      tactile: {
        left: tactileLeft,
        right: tactileRight
      },
      manus,
      vive,
      viveRaw,
      dji,
      audio: {
        available: Boolean(media.audioPath),
        url: media.audioPath ? mediaUrl(sessionId, 'audio') : null,
        metadata: audioMeta
      }
    },
    counts: {
      tactileLeft: tactileLeft.length,
      tactileRight: tactileRight.length,
      manus: manus.length,
      vive: vive.length,
      viveRaw: viveRaw.length,
      djiHead: dji.head?.timeline.length || 0,
      djiLeft: dji.left?.timeline.length || 0,
      djiRight: dji.right?.timeline.length || 0
    }
  };
}

function registerReplayApi({ app, repoRoot, log }) {
  const replayRoots = [
    path.join(repoRoot, 'data'),
    path.join(repoRoot, 'offline_align', 'data_raw'),
    path.join(repoRoot, 'data_raw')
  ];

  async function findSessionLocation(sessionId) {
    for (const replayRoot of replayRoots) {
      if (!await pathExists(replayRoot)) {
        continue;
      }
      try {
        const sessionDir = await resolveSessionDir(replayRoot, sessionId);
        return { dataRoot: replayRoot, sessionDir };
      } catch (error) {
        if (error.statusCode !== 404) {
          throw error;
        }
      }
    }
    throw httpError(404, `未找到录制 session: ${sessionId}`);
  }

  app.get('/api/replay/sessions', asyncRoute(async (_req, res) => {
    const sessions = [];
    const seen = new Set();

    for (const replayRoot of replayRoots) {
      if (!await pathExists(replayRoot)) {
        continue;
      }
      const entries = await fs.promises.readdir(replayRoot, { withFileTypes: true });
      const sessionIds = entries
        .filter((entry) => entry.isDirectory())
        .map((entry) => entry.name)
        .sort()
        .reverse();

      for (const sessionId of sessionIds) {
        if (seen.has(sessionId)) {
          continue;
        }
        const sessionDir = path.join(replayRoot, sessionId);
        if (!await detectSessionFormat(sessionDir)) {
          continue;
        }
        sessions.push(await buildSessionManifest(repoRoot, replayRoot, sessionId, sessionDir));
        seen.add(sessionId);
      }
    }

    res.json({ ok: true, sessions });
  }));

  app.get('/api/replay/session/:sessionId', asyncRoute(async (req, res) => {
    const { dataRoot, sessionDir } = await findSessionLocation(req.params.sessionId);
    const manifest = await buildSessionManifest(repoRoot, dataRoot, req.params.sessionId, sessionDir);
    res.json({ ok: true, session: manifest });
  }));

  app.get('/api/replay/session/:sessionId/data', asyncRoute(async (req, res) => {
    const { dataRoot, sessionDir } = await findSessionLocation(req.params.sessionId);
    const data = await buildReplayData(repoRoot, dataRoot, req.params.sessionId, sessionDir);
    res.set('Cache-Control', 'no-store');
    res.json(data);
  }));

  app.get('/api/replay/session/:sessionId/media/:mediaKey', asyncRoute(async (req, res) => {
    const { sessionDir } = await findSessionLocation(req.params.sessionId);
    const media = await resolveMedia(sessionDir);
    const mediaKey = req.params.mediaKey;
    let mediaPath = null;

    if (mediaKey === 'audio') {
      mediaPath = media.audioPath;
    } else {
      const videoMatch = /^([a-z]+)-video$/.exec(mediaKey);
      if (videoMatch && media.videos[videoMatch[1]]) {
        mediaPath = media.videos[videoMatch[1]].videoPath;
      }
    }

    if (!mediaPath || !await pathExists(mediaPath)) {
      throw httpError(404, '媒体文件不存在');
    }

    const resolvedMediaPath = path.resolve(mediaPath);
    if (!isPathInside(sessionDir, resolvedMediaPath)) {
      throw httpError(400, '非法媒体路径');
    }

    log.debug(`[Replay] 发送媒体: ${resolvedMediaPath}`);
    res.sendFile(resolvedMediaPath);
  }));
}

module.exports = {
  registerReplayApi
};
