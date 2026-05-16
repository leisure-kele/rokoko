/**
 * 浏览器端麦克风录制 HTTP API
 *
 * 接收采集页通过 fetch 上传的 webm/opus 音频 blob，写入当前会话的
 * sound_capture/ 目录，并保存校准提示音元数据（capture_meta.json）。
 */
const express = require('express');
const { parseBacksoundProfileHeaders } = require('./backsound-profile');

function parseHeaderNumber(headers, headerName) {
  const rawValue = headers[headerName];
  const parsedValue = typeof rawValue === 'string' ? Number.parseFloat(rawValue) : Number.NaN;
  return Number.isFinite(parsedValue) ? parsedValue : undefined;
}

function resolveAudioFileExtension(mimeType, preferredExtension) {
  if (typeof preferredExtension === 'string' && /^[a-z0-9]+$/i.test(preferredExtension)) {
    return preferredExtension.toLowerCase();
  }

  if (typeof mimeType !== 'string') {
    return 'bin';
  }

  if (mimeType.includes('webm')) return 'webm';
  if (mimeType.includes('ogg')) return 'ogg';
  if (mimeType.includes('wav') || mimeType.includes('wave')) return 'wav';
  if (mimeType.includes('mp4') || mimeType.includes('m4a')) return 'm4a';
  if (mimeType.includes('mpeg') || mimeType.includes('mp3')) return 'mp3';

  return 'bin';
}

function registerRecordingAudioApi({ app, recordingSessionManager, log }) {
  app.post('/api/recording/audio', express.raw({
    type: (req) => {
      const contentType = req.headers['content-type'];
      return typeof contentType === 'string'
        ? contentType.startsWith('audio/') || contentType === 'application/octet-stream'
        : false;
    },
    limit: '256mb'
  }), async (req, res) => {
    const audioBuffer = req.body;

    if (!Buffer.isBuffer(audioBuffer) || audioBuffer.length === 0) {
      return res.status(400).json({ ok: false, error: '音频 body 不能为空' });
    }

    const sessionId = typeof req.headers['x-session-id'] === 'string'
      ? req.headers['x-session-id'].trim()
      : '';

    if (!sessionId) {
      return res.status(400).json({ ok: false, error: '缺少 x-session-id' });
    }

    const mimeType = typeof req.headers['content-type'] === 'string'
      ? req.headers['content-type']
      : 'application/octet-stream';
    const fileExtension = resolveAudioFileExtension(mimeType, req.headers['x-audio-file-extension']);

    try {
      const result = await recordingSessionManager.saveAudioCapture({
        sessionId,
        audioBuffer,
        fileExtension,
        mimeType,
        requestedSampleRate: parseHeaderNumber(req.headers, 'x-audio-requested-sample-rate') || 48000,
        actualSampleRate: parseHeaderNumber(req.headers, 'x-audio-actual-sample-rate') || 48000,
        channelCount: parseHeaderNumber(req.headers, 'x-audio-channel-count') || 1,
        captureStartUnixMs: parseHeaderNumber(req.headers, 'x-audio-capture-start-unix-ms'),
        captureStopUnixMs: parseHeaderNumber(req.headers, 'x-audio-capture-stop-unix-ms'),
        captureStartIso: typeof req.headers['x-audio-capture-start-iso'] === 'string'
          ? req.headers['x-audio-capture-start-iso']
          : '',
        captureStopIso: typeof req.headers['x-audio-capture-stop-iso'] === 'string'
          ? req.headers['x-audio-capture-stop-iso']
          : '',
        wallClockStopUnixMs: parseHeaderNumber(req.headers, 'x-audio-wall-clock-stop-unix-ms'),
        wallClockStopIso: typeof req.headers['x-audio-wall-clock-stop-iso'] === 'string'
          ? req.headers['x-audio-wall-clock-stop-iso']
          : '',
        recorderType: typeof req.headers['x-audio-recorder-type'] === 'string'
          ? req.headers['x-audio-recorder-type']
          : 'MediaRecorder',
        durationMs: parseHeaderNumber(req.headers, 'x-audio-duration-ms') || 0,
        sampleCount: parseHeaderNumber(req.headers, 'x-audio-sample-count') || 0,
        byteLength: audioBuffer.length,
        backsoundProfile: parseBacksoundProfileHeaders(req.headers)
      });

      return res.json({ ok: true, ...result });
    } catch (error) {
      log.error(`保存录音失败: ${error.message}`);
      return res.status(400).json({ ok: false, error: error.message });
    }
  });
}

module.exports = {
  registerRecordingAudioApi
};
