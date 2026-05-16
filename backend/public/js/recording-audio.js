// 采集页音频模块：播放校准提示音、调用 MediaRecorder 录制麦克风，
// 并把音频 blob 与元数据上传给 recording-audio-api 的后端接口。
(function attachRecordingAudio(global) {
  const DEFAULT_BACKING_AUDIO_URL = '/sources/backsound/collector_01.mp3';
  const BACKSOUND_DESIGN_VERSION = 'collector_spread_signature_v2';
  const DEFAULT_WAV_MIME_TYPE = 'audio/wav';
  const DEFAULT_AUDIO_VOLUME_INTENSITY = 10;
  const AUDIO_INPUT_MIN_ACTIVE_RMS = 0.003;
  const AUDIO_INPUT_MIN_ACTIVE_PEAK = 0.015;
  const AUDIO_INPUT_WARNING_MIN_DURATION_MS = 2500;
  const AUDIO_INPUT_WARNING_WINDOW_MS = 3000;
  const AUDIO_INPUT_CHUNK_TIMEOUT_MS = 1500;
  const DEFAULT_BACKSOUND_PROFILE = {
    collectorId: 'collector_01',
    signatureSeed: 20260428,
    backsoundUrl: DEFAULT_BACKING_AUDIO_URL,
    designVersion: BACKSOUND_DESIGN_VERSION,
    signatureStartS: 0.5,
    signatureDurationS: 2.5,
    matchBandHz: [3500, 14500],
  };

  function buildRawMicrophoneConstraints(requestedSampleRate) {
    return {
      sampleRate: { ideal: requestedSampleRate },
      channelCount: { ideal: 1 },
      echoCancellation: false,
      noiseSuppression: false,
      autoGainControl: false,
      googEchoCancellation: false,
      googAutoGainControl: false,
      googNoiseSuppression: false,
      googHighpassFilter: false,
      googTypingNoiseDetection: false,
      googAudioMirroring: false,
      mozNoiseSuppression: false,
      mozAutoGainControl: false,
    };
  }

  function normalizeVolumeIntensity(value, fallback = DEFAULT_AUDIO_VOLUME_INTENSITY) {
    const parsed = Number(value);
    if (Number.isFinite(parsed) && parsed >= 0 && parsed <= 10) {
      return parsed;
    }
    return fallback;
  }

  function toAudioElementVolume(volumeIntensity) {
    return normalizeVolumeIntensity(volumeIntensity) / DEFAULT_AUDIO_VOLUME_INTENSITY;
  }

  function createRecordingAudioController({
    socket,
    backingAudioUrl = DEFAULT_BACKING_AUDIO_URL,
    backsoundProfile = null,
    backsoundVolumeIntensity = DEFAULT_AUDIO_VOLUME_INTENSITY,
    startAckTimeoutMs = 8000,
    getUserMediaTimeoutMs = 10000,
    firstAudioChunkTimeoutMs = 3000
  } = {}) {
    if (!socket) {
      throw new Error('createRecordingAudioController 需要 socket 实例');
    }

    let backingAudio = null;
    let microphoneCapture = null;
    let backingAudioPlayedForActiveRecording = false;
    let activeBacksoundProfile = normalizeBacksoundProfile({
      ...DEFAULT_BACKSOUND_PROFILE,
      ...(backsoundProfile || {}),
      backsoundUrl: (backsoundProfile && backsoundProfile.backsoundUrl) || backingAudioUrl || DEFAULT_BACKING_AUDIO_URL,
    });
    let lastBackingAudioTiming = null;

    function normalizeBacksoundProfile(profile = {}) {
      const matchBandHz = Array.isArray(profile.matchBandHz) && profile.matchBandHz.length >= 2
        ? [Number(profile.matchBandHz[0]), Number(profile.matchBandHz[1])]
        : DEFAULT_BACKSOUND_PROFILE.matchBandHz.slice();
      return {
        collectorId: typeof profile.collectorId === 'string' && profile.collectorId
          ? profile.collectorId
          : DEFAULT_BACKSOUND_PROFILE.collectorId,
        signatureSeed: Number.isFinite(Number(profile.signatureSeed))
          ? Number(profile.signatureSeed)
          : DEFAULT_BACKSOUND_PROFILE.signatureSeed,
        backsoundUrl: typeof profile.backsoundUrl === 'string' && profile.backsoundUrl
          ? profile.backsoundUrl
          : DEFAULT_BACKSOUND_PROFILE.backsoundUrl,
        designVersion: typeof profile.designVersion === 'string' && profile.designVersion
          ? profile.designVersion
          : DEFAULT_BACKSOUND_PROFILE.designVersion,
        signatureStartS: Number.isFinite(Number(profile.signatureStartS))
          ? Number(profile.signatureStartS)
          : DEFAULT_BACKSOUND_PROFILE.signatureStartS,
        signatureDurationS: Number.isFinite(Number(profile.signatureDurationS))
          ? Number(profile.signatureDurationS)
          : DEFAULT_BACKSOUND_PROFILE.signatureDurationS,
        matchBandHz: [
          Number.isFinite(matchBandHz[0]) ? matchBandHz[0] : DEFAULT_BACKSOUND_PROFILE.matchBandHz[0],
          Number.isFinite(matchBandHz[1]) ? matchBandHz[1] : DEFAULT_BACKSOUND_PROFILE.matchBandHz[1],
        ],
      };
    }

    function setBacksoundProfile(profile = {}) {
      const normalized = normalizeBacksoundProfile(profile);
      const previousUrl = activeBacksoundProfile.backsoundUrl;
      activeBacksoundProfile = normalized;
      if (backingAudio && normalized.backsoundUrl !== previousUrl) {
        stopBackingAudio({ reset: true });
        backingAudio = null;
        ensureBackingAudio();
      }
      return activeBacksoundProfile;
    }

    function getBacksoundProfile() {
      return { ...activeBacksoundProfile, matchBandHz: activeBacksoundProfile.matchBandHz.slice() };
    }

    function ensureBackingAudio() {
      if (backingAudio) {
        return backingAudio;
      }

      backingAudio = new Audio(activeBacksoundProfile.backsoundUrl || backingAudioUrl || DEFAULT_BACKING_AUDIO_URL);
      backingAudio.loop = false;
      backingAudio.preload = 'auto';
      backingAudio.volume = toAudioElementVolume(backsoundVolumeIntensity);
      return backingAudio;
    }

    function stopBackingAudio({ reset = true } = {}) {
      if (!backingAudio) {
        return;
      }

      backingAudio.pause();

      if (reset) {
        backingAudioPlayedForActiveRecording = false;
        try {
          backingAudio.currentTime = 0;
        } catch (error) {
          console.warn('[Recording Audio] 重置播放位置失败:', error);
        }
      }
    }

    async function startBackingAudio({ showAlertOnFailure = false } = {}) {
      const audio = ensureBackingAudio();

      if (backingAudioPlayedForActiveRecording) {
        return true;
      }

      if (!audio.paused && !audio.ended) {
        backingAudioPlayedForActiveRecording = true;
        return true;
      }

      try {
        audio.loop = false;
        audio.volume = toAudioElementVolume(backsoundVolumeIntensity);
        audio.currentTime = 0;
        const playRequest = createPcTimestampSnapshot();
        await audio.play();
        const playResolved = createPcTimestampSnapshot();
        lastBackingAudioTiming = {
          playRequestUnixMs: playRequest.pcArrivalUnixMs,
          playRequestIso: playRequest.pcArrivalIso,
          playResolvedUnixMs: playResolved.pcArrivalUnixMs,
          playResolvedIso: playResolved.pcArrivalIso,
        };
        backingAudioPlayedForActiveRecording = true;
        return true;
      } catch (error) {
        console.error('[Recording Audio] 启动播放失败:', error);
        stopBackingAudio({ reset: true });

        if (showAlertOnFailure) {
          global.alert('无法播放录制对齐音频。请确认所选 collector 音频存在且浏览器允许当前页面播放音频。');
        }

        return false;
      }
    }

    function playCueAudio(url, { showAlertOnFailure = false, volumeIntensity = DEFAULT_AUDIO_VOLUME_INTENSITY } = {}) {
      if (typeof url !== 'string' || !url) {
        return Promise.reject(new Error('提示音 URL 不能为空'));
      }

      const audio = new Audio(url);
      audio.loop = false;
      audio.preload = 'auto';
      audio.volume = toAudioElementVolume(volumeIntensity);

      return new Promise((resolve, reject) => {
        let settled = false;

        function cleanup() {
          audio.removeEventListener('ended', handleEnded);
          audio.removeEventListener('error', handleError);
        }

        function finish(value) {
          if (settled) {
            return;
          }
          settled = true;
          cleanup();
          resolve(value);
        }

        function fail(error) {
          if (settled) {
            return;
          }
          settled = true;
          cleanup();
          audio.pause();
          try {
            audio.currentTime = 0;
          } catch (resetError) {
            console.warn('[Recording Audio] 重置提示音播放位置失败:', resetError);
          }

          const cueError = error instanceof Error
            ? error
            : new Error(`无法播放提示音: ${url}`);
          console.error('[Recording Audio] 提示音播放失败:', cueError);

          if (showAlertOnFailure) {
            global.alert(cueError.message);
          }

          reject(cueError);
        }

        function handleEnded() {
          finish(true);
        }

        function handleError() {
          fail(new Error(`无法播放提示音: ${url}`));
        }

        audio.addEventListener('ended', handleEnded, { once: true });
        audio.addEventListener('error', handleError, { once: true });

        try {
          audio.currentTime = 0;
        } catch (error) {
          console.warn('[Recording Audio] 设置提示音播放位置失败:', error);
        }

        Promise.resolve(audio.play()).catch(fail);
      });
    }

    function createPcTimestampSnapshot() {
      const unixMs = global.performance.timeOrigin + global.performance.now();
      return {
        pcArrivalUnixMs: unixMs,
        pcArrivalIso: new Date(unixMs).toISOString()
      };
    }

    function createIsoFromUnixMs(unixMs) {
      return new Date(unixMs).toISOString();
    }

    function waitWithTimeout(promiseFactory, timeoutMs, timeoutMessage) {
      return new Promise((resolve, reject) => {
        let settled = false;
        const timeoutId = global.setTimeout(() => {
          settled = true;
          reject(new Error(timeoutMessage));
        }, timeoutMs);

        Promise.resolve()
          .then(() => promiseFactory())
          .then((value) => {
            if (settled) {
              if (value && value.getTracks) {
                value.getTracks().forEach((track) => track.stop());
              }
              return;
            }

            settled = true;
            global.clearTimeout(timeoutId);
            resolve(value);
          })
          .catch((error) => {
            if (settled) {
              return;
            }

            settled = true;
            global.clearTimeout(timeoutId);
            reject(error);
          });
      });
    }

    function convertFloat32ToInt16(float32Samples) {
      const pcm = new Int16Array(float32Samples.length);
      for (let index = 0; index < float32Samples.length; index += 1) {
        const sample = Math.max(-1, Math.min(1, float32Samples[index]));
        pcm[index] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
      }
      return pcm;
    }

    function encodePcm16Wav({ samples, sampleRate, channelCount }) {
      const bytesPerSample = 2;
      const dataByteLength = samples.length * bytesPerSample;
      const headerByteLength = 44;
      const buffer = new ArrayBuffer(headerByteLength + dataByteLength);
      const view = new DataView(buffer);

      function writeAscii(offset, text) {
        for (let index = 0; index < text.length; index += 1) {
          view.setUint8(offset + index, text.charCodeAt(index));
        }
      }

      writeAscii(0, 'RIFF');
      view.setUint32(4, 36 + dataByteLength, true);
      writeAscii(8, 'WAVE');
      writeAscii(12, 'fmt ');
      view.setUint32(16, 16, true);
      view.setUint16(20, 1, true);
      view.setUint16(22, channelCount, true);
      view.setUint32(24, sampleRate, true);
      view.setUint32(28, sampleRate * channelCount * bytesPerSample, true);
      view.setUint16(32, channelCount * bytesPerSample, true);
      view.setUint16(34, bytesPerSample * 8, true);
      writeAscii(36, 'data');
      view.setUint32(40, dataByteLength, true);

      const pcmSamples = convertFloat32ToInt16(samples);
      for (let index = 0; index < pcmSamples.length; index += 1) {
        view.setInt16(headerByteLength + index * bytesPerSample, pcmSamples[index], true);
      }

      return new Blob([buffer], { type: DEFAULT_WAV_MIME_TYPE });
    }

    function emitSocketAction(eventName, payload = {}) {
      return new Promise((resolve, reject) => {
        const timeoutId = global.setTimeout(() => {
          reject(new Error(`${eventName} 超时，后端未返回结果`));
        }, startAckTimeoutMs);

        socket.emit(eventName, payload, (response) => {
          global.clearTimeout(timeoutId);

          if (!response || response.ok !== false) {
            resolve(response ? response.status : null);
            return;
          }

          reject(new Error(response.message || `${eventName} 失败`));
        });
      });
    }

    function extractTrackProcessingState(track) {
      if (!track || typeof track.getSettings !== 'function') {
        return {};
      }

      const settings = track.getSettings() || {};
      return {
        sampleRate: Number.isFinite(settings.sampleRate) ? settings.sampleRate : null,
        channelCount: Number.isFinite(settings.channelCount) ? settings.channelCount : null,
        echoCancellation: typeof settings.echoCancellation === 'boolean' ? settings.echoCancellation : null,
        noiseSuppression: typeof settings.noiseSuppression === 'boolean' ? settings.noiseSuppression : null,
        autoGainControl: typeof settings.autoGainControl === 'boolean' ? settings.autoGainControl : null,
        latency: Number.isFinite(settings.latency) ? settings.latency : null,
        deviceId: typeof settings.deviceId === 'string' ? settings.deviceId : '',
      };
    }

    function reportUnexpectedTrackProcessingState(processingState) {
      if (!processingState) {
        return;
      }

      const activeProcessors = [
        processingState.echoCancellation ? 'echoCancellation' : '',
        processingState.noiseSuppression ? 'noiseSuppression' : '',
        processingState.autoGainControl ? 'autoGainControl' : '',
      ].filter(Boolean);

      if (activeProcessors.length > 0) {
        console.warn('[Recording Audio] 浏览器/系统仍启用了音频处理:', {
          activeProcessors,
          processingState,
        });
      }

      if (Number.isFinite(processingState.sampleRate) && processingState.sampleRate < 44100) {
        console.warn('[Recording Audio] 浏览器实际麦克风采样率低于 44.1kHz:', processingState.sampleRate);
      }
    }

    async function startMicrophoneCapture({ showAlertOnFailure = false } = {}) {
      if (microphoneCapture) {
        return microphoneCapture;
      }

      if (!global.navigator.mediaDevices || typeof global.navigator.mediaDevices.getUserMedia !== 'function') {
        if (showAlertOnFailure) {
          global.alert('当前浏览器不支持麦克风录音。');
        }
        throw new Error('当前浏览器不支持 getUserMedia');
      }

      if (typeof global.AudioContext === 'undefined' && typeof global.webkitAudioContext === 'undefined') {
        if (showAlertOnFailure) {
          global.alert('当前浏览器不支持 Web Audio API，无法录制高质量 PCM 音频。');
        }
        throw new Error('当前浏览器不支持 AudioContext');
      }

      const setupStartedAt = createPcTimestampSnapshot();
      const requestedSampleRate = 48000;
      const rawMicrophoneConstraints = buildRawMicrophoneConstraints(requestedSampleRate);
      const stream = await waitWithTimeout(
        () => global.navigator.mediaDevices.getUserMedia({
          audio: rawMicrophoneConstraints
        }),
        getUserMediaTimeoutMs,
        '等待麦克风授权超时。请检查浏览器顶部是否弹出了权限请求，并允许当前页面访问麦克风。'
      );
      const track = stream.getAudioTracks()[0] || null;
      if (track && typeof track.applyConstraints === 'function') {
        try {
          await track.applyConstraints(rawMicrophoneConstraints);
        } catch (error) {
          console.warn('[Recording Audio] 再次关闭浏览器音频处理失败:', error);
        }
      }

      const processingState = extractTrackProcessingState(track);
      reportUnexpectedTrackProcessingState(processingState);
      const AudioContextCtor = global.AudioContext || global.webkitAudioContext;
      const audioContext = new AudioContextCtor({ sampleRate: requestedSampleRate, latencyHint: 'interactive' });
      const sourceNode = audioContext.createMediaStreamSource(stream);
      const processorNode = audioContext.createScriptProcessor(4096, 1, 1);
      const pcmChunks = [];
      const sinkNode = audioContext.createMediaStreamDestination();
      let firstSampleTimestamp = null;
      let resolveFirstAudioChunk = null;
      const audioInputDiagnostics = {
        startedAtMs: global.performance.now(),
        readyAtMs: 0,
        lastChunkAtMs: 0,
        sampleCount: 0,
        sumSquares: 0,
        peak: 0
      };
      const firstAudioChunkPromise = new Promise((resolve) => {
        resolveFirstAudioChunk = resolve;
      });

      processorNode.onaudioprocess = (event) => {
        const inputChannel = event.inputBuffer.getChannelData(0);
        const chunk = new Float32Array(inputChannel);
        let chunkSumSquares = 0;
        let chunkPeak = 0;
        for (let index = 0; index < inputChannel.length; index += 1) {
          const absSample = Math.abs(inputChannel[index]);
          chunkSumSquares += inputChannel[index] * inputChannel[index];
          if (absSample > chunkPeak) {
            chunkPeak = absSample;
          }
        }
        const chunkAtMs = global.performance.now();
        if (!audioInputDiagnostics.readyAtMs) {
          audioInputDiagnostics.readyAtMs = chunkAtMs;
        }
        if (chunkAtMs - audioInputDiagnostics.readyAtMs <= AUDIO_INPUT_WARNING_WINDOW_MS) {
          audioInputDiagnostics.lastChunkAtMs = chunkAtMs;
          audioInputDiagnostics.sampleCount += inputChannel.length;
          audioInputDiagnostics.sumSquares += chunkSumSquares;
          audioInputDiagnostics.peak = Math.max(audioInputDiagnostics.peak, chunkPeak);
        }
        pcmChunks.push(chunk);

        if (!firstSampleTimestamp) {
          const processTimestamp = createPcTimestampSnapshot();
          const effectiveSampleRate = Number.isFinite(audioContext.sampleRate)
            ? audioContext.sampleRate
            : requestedSampleRate;
          const chunkDurationMs = effectiveSampleRate > 0
            ? (chunk.length / effectiveSampleRate) * 1000
            : 0;
          const firstSampleUnixMs = Math.max(
            setupStartedAt.pcArrivalUnixMs,
            processTimestamp.pcArrivalUnixMs - chunkDurationMs
          );
          firstSampleTimestamp = {
            pcArrivalUnixMs: firstSampleUnixMs,
            pcArrivalIso: createIsoFromUnixMs(firstSampleUnixMs)
          };

          if (typeof resolveFirstAudioChunk === 'function') {
            resolveFirstAudioChunk(firstSampleTimestamp);
            resolveFirstAudioChunk = null;
          }
        }
      };

      sourceNode.connect(processorNode);
      processorNode.connect(sinkNode);

      if (audioContext.state === 'suspended') {
        await audioContext.resume();
      }

      let captureAnchor = null;
      try {
        captureAnchor = await waitWithTimeout(
          () => firstAudioChunkPromise,
          firstAudioChunkTimeoutMs,
          '麦克风已启动，但未收到任何音频样本'
        );
      } catch (error) {
        processorNode.onaudioprocess = null;
        sourceNode.disconnect();
        processorNode.disconnect();

        if (audioContext.state !== 'closed') {
          await audioContext.close();
        }

        stream.getTracks().forEach((streamTrack) => streamTrack.stop());
        throw error;
      }

      const actualSampleRate = Number.isFinite(audioContext.sampleRate) ? audioContext.sampleRate : requestedSampleRate;
      const actualChannelCount = Number.isFinite(processingState.channelCount)
        ? processingState.channelCount
        : 1;

      microphoneCapture = {
        stream,
        track,
        audioContext,
        sourceNode,
        processorNode,
        pcmChunks,
        requestedSampleRate,
        actualSampleRate,
        channelCount: actualChannelCount,
        mimeType: DEFAULT_WAV_MIME_TYPE,
        captureAnchorUnixMs: captureAnchor.pcArrivalUnixMs,
        captureAnchorIso: captureAnchor.pcArrivalIso,
        recorderType: 'WebAudioPCM',
        processingState,
        sinkNode,
        backsoundProfile: getBacksoundProfile(),
        audioInputDiagnostics,
      };

      return microphoneCapture;
    }

    function getAudioInputDiagnostics() {
      const capture = microphoneCapture;
      if (!capture) {
        return { active: false, warning: '' };
      }

      const diagnostics = capture.audioInputDiagnostics || {};
      const nowMs = global.performance.now();
      const sampleRate = capture.actualSampleRate || capture.requestedSampleRate || 48000;
      const sampleCount = Number(diagnostics.sampleCount) || 0;
      const rms = sampleCount > 0
        ? Math.sqrt((Number(diagnostics.sumSquares) || 0) / sampleCount)
        : 0;
      const peak = Number(diagnostics.peak) || 0;
      const durationMs = sampleRate > 0 ? (sampleCount / sampleRate) * 1000 : 0;
      const readyAtMs = Number(diagnostics.readyAtMs) || Number(diagnostics.startedAtMs) || nowMs;
      const elapsedMs = Math.max(0, nowMs - readyAtMs);
      const complete = elapsedMs >= AUDIO_INPUT_WARNING_WINDOW_MS;
      let warning = '';

      if (!sampleCount && elapsedMs >= AUDIO_INPUT_CHUNK_TIMEOUT_MS) {
        warning = '\u9ea6\u514b\u98ce\u5df2\u542f\u52a8\uff0c\u4f46\u672a\u6536\u5230\u97f3\u9891\u6837\u672c';
      } else if (
        durationMs >= AUDIO_INPUT_WARNING_MIN_DURATION_MS
        && peak < AUDIO_INPUT_MIN_ACTIVE_PEAK
        && rms < AUDIO_INPUT_MIN_ACTIVE_RMS
      ) {
        warning = '\u9ea6\u514b\u98ce\u8f93\u5165\u8fc7\u4f4e\uff0c\u7591\u4f3c\u672a\u5f00\u9ea6\u3001\u65e0\u58f0\u97f3\u6216\u53ea\u6709\u5e95\u566a';
      }

      return {
        active: true,
        complete,
        warning,
        rms,
        peak,
        sampleCount,
        durationMs
      };
    }

    async function stopMicrophoneCapture({ discard = false } = {}) {
      if (!microphoneCapture) {
        return null;
      }

      const capture = microphoneCapture;
      microphoneCapture = null;
      const captureStop = createPcTimestampSnapshot();

      const finalize = async () => {
        capture.processorNode.onaudioprocess = null;
        capture.sourceNode.disconnect();
        capture.processorNode.disconnect();

        if (capture.audioContext && capture.audioContext.state !== 'closed') {
          await capture.audioContext.close();
        }

        capture.stream.getTracks().forEach((track) => track.stop());

        if (discard) {
          return null;
        }

        const totalLength = capture.pcmChunks.reduce((length, chunk) => length + chunk.length, 0);
        const samples = new Float32Array(totalLength);
        let offset = 0;
        capture.pcmChunks.forEach((chunk) => {
          samples.set(chunk, offset);
          offset += chunk.length;
        });
        const blob = encodePcm16Wav({
          samples,
          sampleRate: capture.actualSampleRate || capture.requestedSampleRate || 48000,
          channelCount: 1,
        });
        const sampleRate = capture.actualSampleRate || capture.requestedSampleRate || 48000;
        const durationMs = sampleRate > 0 ? (totalLength / sampleRate) * 1000 : 0;
        const captureStopUnixMs = capture.captureAnchorUnixMs + durationMs;

        return {
          ...capture,
          blob,
          sampleCount: totalLength,
          captureStopUnixMs,
          captureStopIso: createIsoFromUnixMs(captureStopUnixMs),
          wallClockStopUnixMs: captureStop.pcArrivalUnixMs,
          wallClockStopIso: captureStop.pcArrivalIso,
          durationMs,
          backsoundProfile: capture.backsoundProfile || getBacksoundProfile(),
          backsoundPlayback: lastBackingAudioTiming || {}
        };
      };

      return finalize();
    }

    function resolveAudioFileExtension(mimeType) {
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

    async function uploadMicrophoneCapture(sessionId, capture) {
      if (!capture || !capture.blob) {
        return null;
      }
      const profile = normalizeBacksoundProfile(capture.backsoundProfile || activeBacksoundProfile);
      const playback = capture.backsoundPlayback || {};

      const response = await global.fetch('/api/recording/audio', {
        method: 'POST',
        headers: {
          'Content-Type': capture.blob.type || 'application/octet-stream',
          'x-session-id': sessionId,
          'x-audio-file-extension': resolveAudioFileExtension(capture.blob.type),
          'x-audio-requested-sample-rate': String(capture.requestedSampleRate || 48000),
          'x-audio-actual-sample-rate': String(capture.actualSampleRate || capture.requestedSampleRate || 48000),
          'x-audio-channel-count': String(capture.channelCount || 1),
          'x-audio-processing-state': JSON.stringify(capture.processingState || {}),
          'x-audio-capture-start-unix-ms': String(capture.captureAnchorUnixMs),
          'x-audio-capture-start-iso': capture.captureAnchorIso,
          'x-audio-capture-stop-unix-ms': String(capture.captureStopUnixMs),
          'x-audio-capture-stop-iso': capture.captureStopIso,
          'x-audio-duration-ms': String(capture.durationMs || 0),
          'x-audio-sample-count': String(capture.sampleCount || 0),
          'x-audio-wall-clock-stop-unix-ms': String(capture.wallClockStopUnixMs || capture.captureStopUnixMs || 0),
          'x-audio-wall-clock-stop-iso': capture.wallClockStopIso || capture.captureStopIso || '',
          'x-audio-recorder-type': capture.recorderType || 'MediaRecorder',
          'x-backsound-collector-id': profile.collectorId,
          'x-backsound-seed': String(profile.signatureSeed),
          'x-backsound-url': profile.backsoundUrl,
          'x-backsound-design-version': profile.designVersion,
          'x-backsound-signature-start-s': String(profile.signatureStartS),
          'x-backsound-signature-duration-s': String(profile.signatureDurationS),
          'x-backsound-match-band-low-hz': String(profile.matchBandHz[0]),
          'x-backsound-match-band-high-hz': String(profile.matchBandHz[1]),
          'x-backsound-play-request-unix-ms': String(playback.playRequestUnixMs || 0),
          'x-backsound-play-resolved-unix-ms': String(playback.playResolvedUnixMs || 0)
        },
        body: capture.blob
      });

      const payload = await response.json();
      if (!response.ok || !payload.ok) {
        throw new Error(payload && payload.error ? payload.error : '上传录音失败');
      }

      return payload;
    }

    function syncBackingAudioForRecordingState({ phase, isConnected }) {
      if (phase === 'recording' && isConnected) {
        void startBackingAudio({ showAlertOnFailure: false });
        return;
      }

      if (phase !== 'starting') {
        stopBackingAudio({ reset: true });
      }
    }

    function initialize() {
      ensureBackingAudio().load();
    }

    async function abortActiveCapture() {
      stopBackingAudio({ reset: true });
      await stopMicrophoneCapture({ discard: true });
    }

    return {
      initialize,
      setBacksoundProfile,
      getBacksoundProfile,
      startBackingAudio,
      stopBackingAudio,
      playCueAudio,
      syncBackingAudioForRecordingState,
      emitSocketAction,
      startMicrophoneCapture,
      stopMicrophoneCapture,
      uploadMicrophoneCapture,
      getAudioInputDiagnostics,
      abortActiveCapture
    };
  }

  global.RecordingAudio = {
    createRecordingAudioController
  };
})(window);
