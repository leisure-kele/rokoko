// 视频流 UI：接收后端推送的 JPEG 帧，动态创建 / 切换流卡片
// （当前仅保留 unity-main-camera 一路），并维护广播面板的帧率 / 延迟指标。
(function attachVideoStreamUI(global) {
  const DEFAULT_VIDEO_SOURCES = ['unity-main-camera'];
  const DEFAULT_VIDEO_SOURCE_ORDER = ['unity-main-camera'];
  const DEFAULT_BROADCAST_METRIC_ITEMS = [
    { key: 'unityFps', label: 'unity流帧率' },
    { key: 'unityLatency', label: 'unity流延迟' }
  ];
  const DEFAULT_VIDEO_SOURCE_BROADCAST_KEYS = {
    'unity-main-camera': { fps: 'unityFps', latency: 'unityLatency' }
  };

  function normalizeVideoSourceName(source) {
    if (typeof source === 'string' && source.trim().length > 0) {
      return source.trim();
    }

    return 'unknown-source';
  }

  function getVideoSourceTitle(source) {
    if (source === 'unity-main-camera') {
      return 'Unity Main Camera';
    }

    return source;
  }

  function resolveElement(target) {
    if (typeof target === 'string') {
      return document.getElementById(target);
    }

    return target || null;
  }

  function createVideoStreamManager({
    filterContainerId = 'video-source-filters',
    fixedLayoutInputId = 'video-fixed-layout',
    auxiliaryContainerId = 'aux-video-sources',
    broadcastPanelId = 'broadcast-panel',
    layoutTargets = {},
    defaultVideoSources = DEFAULT_VIDEO_SOURCES,
    videoSourceOrder = DEFAULT_VIDEO_SOURCE_ORDER,
    broadcastMetricItems = DEFAULT_BROADCAST_METRIC_ITEMS,
    videoSourceBroadcastKeys = DEFAULT_VIDEO_SOURCE_BROADCAST_KEYS,
    findClosestTactile = null
  } = {}) {
    const videoCards = new Map();
    const videoFpsWindows = new Map();
    const lastVideoFrameBySource = new Map();
    const videoFilterItems = new Map();
    const videoSourceVisibility = new Map();
    const broadcastMetricState = new Map(broadcastMetricItems.map((item) => [item.key, '-']));
    const broadcastMetricElements = new Map();

    const videoFilterContainerElement = document.getElementById(filterContainerId);
    const videoFixedLayoutElement = document.getElementById(fixedLayoutInputId);
    const auxiliaryVideoContainerElement = document.getElementById(auxiliaryContainerId);
    const broadcastPanelElement = document.getElementById(broadcastPanelId);
    const resolvedLayoutTargets = Object.fromEntries(
      Object.entries(layoutTargets).map(([source, target]) => [source, resolveElement(target)])
    );

    let fixedVideoLayoutEnabled = videoFixedLayoutElement ? videoFixedLayoutElement.checked : true;

    initializeBroadcastPanel();

    if (videoFixedLayoutElement) {
      videoFixedLayoutElement.addEventListener('change', () => {
        fixedVideoLayoutEnabled = videoFixedLayoutElement.checked;
        applyVideoCardLayoutAndFilter();
      });
    }

    defaultVideoSources.forEach((source) => {
      ensureVideoCard(source);
    });
    applyVideoCardLayoutAndFilter();

    function initializeBroadcastPanel() {
      if (!broadcastPanelElement) {
        return;
      }

      broadcastPanelElement.innerHTML = '';
      broadcastMetricItems.forEach((item) => {
        const row = document.createElement('div');
        row.className = 'broadcast-item';

        const label = document.createElement('span');
        label.className = 'broadcast-label';
        label.textContent = `${item.label}: `;

        const value = document.createElement('span');
        value.className = 'broadcast-value';
        value.textContent = broadcastMetricState.get(item.key) || '-';

        row.appendChild(label);
        row.appendChild(value);
        broadcastPanelElement.appendChild(row);
        broadcastMetricElements.set(item.key, value);
      });
    }

    function setBroadcastMetric(metricKey, value) {
      if (!metricKey) {
        return;
      }

      const displayValue = typeof value === 'string' && value.trim().length > 0 ? value : '-';
      broadcastMetricState.set(metricKey, displayValue);

      const element = broadcastMetricElements.get(metricKey);
      if (element) {
        element.textContent = displayValue;
      }
    }

    function updateBroadcastMetricsForSource(source, metrics) {
      const mapping = videoSourceBroadcastKeys[source];
      if (!mapping || !metrics || typeof metrics !== 'object') {
        return;
      }

      if (Object.prototype.hasOwnProperty.call(metrics, 'fps')) {
        setBroadcastMetric(mapping.fps, metrics.fps);
      }

      if (Object.prototype.hasOwnProperty.call(metrics, 'latency')) {
        setBroadcastMetric(mapping.latency, metrics.latency);
      }
    }

    function getVideoMountElement(source) {
      return resolvedLayoutTargets[source] || auxiliaryVideoContainerElement;
    }

    function updateVideoAspectRatio(refs, width, height) {
      if (!refs || !refs.frameWrap) {
        return;
      }

      const videoWidth = Number.parseInt(width, 10);
      const videoHeight = Number.parseInt(height, 10);
      if (!Number.isFinite(videoWidth) || !Number.isFinite(videoHeight) || videoWidth <= 0 || videoHeight <= 0) {
        return;
      }

      refs.frameWrap.style.setProperty('--stream-aspect-ratio', `${videoWidth} / ${videoHeight}`);
    }

    function updateVideoCardSourceLabels(refs, source) {
      refs.sourceName = source;

      if (refs.source) {
        refs.source.textContent = source;
      }

      if (refs.sourceHeader) {
        refs.sourceHeader.textContent = source;
      }
    }

    function updateVideoCardSyncMetrics(refs, source, captureTimestamp, nowTimestamp, receiveTimestamp = nowTimestamp) {
      if (!Number.isFinite(captureTimestamp)) {
        return;
      }

      const latencyText = `${Math.max(0, receiveTimestamp - captureTimestamp)} ms`;
      if (refs.latency) {
        refs.latency.textContent = latencyText;
      }

      const closest = typeof findClosestTactile === 'function'
        ? findClosestTactile(captureTimestamp)
        : null;
      if (refs.syncDelta) {
        refs.syncDelta.textContent = closest
          ? `${Math.abs(closest.timestamp - captureTimestamp)} ms`
          : '-';
      }

      updateBroadcastMetricsForSource(source, { latency: latencyText });
    }

    function ensureVideoSourceFilterItem(source) {
      const normalizedSource = normalizeVideoSourceName(source);
      if (!videoSourceVisibility.has(normalizedSource)) {
        videoSourceVisibility.set(normalizedSource, true);
      }

      if (videoFilterItems.has(normalizedSource) || !videoFilterContainerElement) {
        return;
      }

      const label = document.createElement('label');
      label.className = 'video-filter-item';
      label.title = normalizedSource;

      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.checked = true;
      checkbox.addEventListener('change', () => {
        videoSourceVisibility.set(normalizedSource, checkbox.checked);
        applyVideoCardLayoutAndFilter();
      });

      const text = document.createElement('span');
      text.textContent = getVideoSourceTitle(normalizedSource);

      label.appendChild(checkbox);
      label.appendChild(text);
      videoFilterContainerElement.appendChild(label);

      videoFilterItems.set(normalizedSource, { label, checkbox, text });
    }

    function applyVideoCardLayoutAndFilter() {
      const insertionOrderSources = Array.from(videoCards.keys());
      const orderedSources = fixedVideoLayoutEnabled
        ? insertionOrderSources.slice().sort((a, b) => {
            const ia = videoSourceOrder.indexOf(a);
            const ib = videoSourceOrder.indexOf(b);
            const pa = ia >= 0 ? ia : videoSourceOrder.length;
            const pb = ib >= 0 ? ib : videoSourceOrder.length;
            if (pa !== pb) {
              return pa - pb;
            }

            return a.localeCompare(b, 'zh-CN');
          })
        : insertionOrderSources;

      orderedSources.forEach((source, index) => {
        const refs = videoCards.get(source);
        if (!refs) {
          return;
        }

        const mountTarget = getVideoMountElement(source);
        if (mountTarget && refs.card.parentElement !== mountTarget) {
          mountTarget.appendChild(refs.card);
        }

        refs.card.style.order = `${index}`;
        refs.card.classList.toggle('stream-card--unity', source === 'unity-main-camera');
        const visible = videoSourceVisibility.get(source) !== false;
        refs.card.style.display = visible ? '' : 'none';
      });
    }

    function ensureVideoCard(source) {
      const normalizedSource = normalizeVideoSourceName(source);
      if (videoCards.has(normalizedSource)) {
        return videoCards.get(normalizedSource);
      }

      const mountTarget = getVideoMountElement(normalizedSource);
      if (!mountTarget) {
        return null;
      }

      const card = document.createElement('div');
      card.className = 'stream-card';
      card.innerHTML = `
        <div class="video-frame-wrap">
          <img class="video-frame" alt="视频流画面" />
          <div class="video-empty"></div>
        </div>
      `;

      const refs = {
        card,
        frameWrap: card.querySelector('.video-frame-wrap'),
        image: card.querySelector('.video-frame'),
        empty: card.querySelector('.video-empty'),
        overlay: null,
        fps: null,
        latency: null,
        syncDelta: null,
        resolution: null,
        frameId: null,
        source: null,
        title: null,
        sourceHeader: null,
        sourceName: normalizedSource
      };

      refs.image.alt = `${getVideoSourceTitle(normalizedSource)} 视频流画面`;
      updateVideoCardSourceLabels(refs, normalizedSource);
      refs.empty.textContent = `等待 ${getVideoSourceTitle(normalizedSource)} 视频流...`;

      mountTarget.appendChild(card);
      videoCards.set(normalizedSource, refs);
      ensureVideoSourceFilterItem(normalizedSource);
      applyVideoCardLayoutAndFilter();
      return refs;
    }

    function handleStatus(status) {
      if (!status) {
        return;
      }

      if (status.sources && typeof status.sources === 'object') {
        Object.entries(status.sources).forEach(([source, sourceStatus]) => {
          updateVideoCardFromStatus(source, sourceStatus);
        });
        return;
      }

      updateVideoCardFromStatus(status.lastSource || 'unknown-source', status);
    }

    function updateVideoCardFromStatus(source, status) {
      if (!status) {
        return;
      }

      const normalizedSource = normalizeVideoSourceName(source || status.lastSource);
      const refs = ensureVideoCard(normalizedSource);
      if (!refs) {
        return;
      }

      if ((status.lastWidth || 0) > 0 && (status.lastHeight || 0) > 0) {
        updateVideoAspectRatio(refs, status.lastWidth, status.lastHeight);
        if (refs.resolution) {
          refs.resolution.textContent = `${status.lastWidth} x ${status.lastHeight}`;
        }
      }

      const frameId = Number.parseInt(status.lastFrameId, 10);
      if (Number.isFinite(frameId) && frameId >= 0) {
        if (refs.frameId) {
          refs.frameId.textContent = frameId;
        }

        lastVideoFrameBySource.set(normalizedSource, frameId);
      }

      const captureTs = Number.parseInt(status.lastCaptureTimestamp, 10);
      const receiveTs = Number.parseInt(status.lastReceiveTimestamp, 10);
      if (Number.isFinite(captureTs) && Number.isFinite(receiveTs) && captureTs > 0) {
        updateVideoCardSyncMetrics(refs, normalizedSource, captureTs, receiveTs, receiveTs);
      }

      updateVideoCardSourceLabels(refs, normalizedSource);
    }

    function handleFrame(frame) {
      if (!frame || typeof frame.imageBase64 !== 'string' || frame.imageBase64.length === 0) {
        return;
      }

      const source = normalizeVideoSourceName(frame.source);
      const refs = ensureVideoCard(source);
      if (!refs) {
        return;
      }

      const frameId = Number.parseInt(frame.frameId, 10);
      const lastFrameId = lastVideoFrameBySource.has(source) ? lastVideoFrameBySource.get(source) : -1;
      if (Number.isFinite(frameId) && frameId < lastFrameId) {
        return;
      }

      if (Number.isFinite(frameId)) {
        lastVideoFrameBySource.set(source, frameId);
        if (refs.frameId) {
          refs.frameId.textContent = frameId;
        }
      }

      const now = Date.now();
      const fpsWindow = videoFpsWindows.has(source) ? videoFpsWindows.get(source) : [];
      fpsWindow.push(now);
      while (fpsWindow.length > 0 && now - fpsWindow[0] > 1000) {
        fpsWindow.shift();
      }

      videoFpsWindows.set(source, fpsWindow);
      if (refs.fps) {
        refs.fps.textContent = `${fpsWindow.length} fps`;
      }
      updateBroadcastMetricsForSource(source, { fps: `${fpsWindow.length} fps` });

      const captureTimestamp = Number.parseInt(frame.timestamp, 10);
      if (Number.isFinite(captureTimestamp)) {
        updateVideoCardSyncMetrics(refs, source, captureTimestamp, now, now);
      }

      if ((frame.width || 0) > 0 && (frame.height || 0) > 0) {
        updateVideoAspectRatio(refs, frame.width, frame.height);
        if (refs.resolution) {
          refs.resolution.textContent = `${frame.width} x ${frame.height}`;
        }
      }

      updateVideoCardSourceLabels(refs, source);

      const format = frame.format || 'jpeg';
      refs.image.src = `data:image/${format};base64,${frame.imageBase64}`;
      refs.empty.style.display = 'none';
    }

    return {
      handleFrame,
      handleStatus,
      ensureVideoCard,
      applyVideoCardLayoutAndFilter
    };
  }

  global.VideoStreamUI = {
    createVideoStreamManager
  };
})(window);
