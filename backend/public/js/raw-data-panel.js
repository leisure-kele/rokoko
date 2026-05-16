// 原始数据面板：按左右手分列展示最近一帧的触觉 / 陀螺仪数值与时间戳。
(function attachRawDataPanel(global) {
  const DEVICE_ORDER = new Map([
    ['左手', 0],
    ['右手', 1]
  ]);
  const DEFAULT_DEVICE_NAME = '未知设备';
  const DEFAULT_TIMESTAMP = '--:--:--.---';

  function formatTimestamp(ts) {
    const d = new Date(ts);
    const hh = String(d.getHours()).padStart(2, '0');
    const mm = String(d.getMinutes()).padStart(2, '0');
    const ss = String(d.getSeconds()).padStart(2, '0');
    const ms = String(d.getMilliseconds()).padStart(3, '0');
    return `${hh}:${mm}:${ss}.${ms}`;
  }

  function getDeviceOrder(deviceName) {
    return DEVICE_ORDER.has(deviceName) ? DEVICE_ORDER.get(deviceName) : 99;
  }

  function getDeviceKey(deviceName, fallbackIndex) {
    return deviceName || `device-${fallbackIndex}`;
  }

  function getFormattedTimestamp(timestamp, locale) {
    return typeof timestamp === 'number'
      ? formatTimestamp(timestamp)
      : new Date().toLocaleTimeString(locale, { hour12: false });
  }

  function normalizePressureData(pressureData) {
    return Array.isArray(pressureData) ? pressureData : [];
  }

  function formatPressureValue(value) {
    const numericValue = Number(value);
    return Number.isFinite(numericValue)
      ? String(numericValue).padStart(2, ' ')
      : ' 0';
  }

  function formatPressureData(pressureData) {
    if (pressureData.length === 0) {
      return 'pressureData: []';
    }

    const formattedValues = pressureData.map(formatPressureValue);
    return `pressureData: [${formattedValues.join(',')}]`;
  }

  function countActiveSensors(pressureData) {
    return pressureData.reduce((count, value) => count + (Number(value) > 0 ? 1 : 0), 0);
  }

  function formatEntry(entry) {
    const stats = entry.stats || {};
    const pressureData = normalizePressureData(entry.pressureData);
    const header = [
      entry.device || DEFAULT_DEVICE_NAME,
      entry.formattedTimestamp || DEFAULT_TIMESTAMP,
      ` max ${stats.max ?? 0}`,
      ` min ${stats.min ?? 0}`,
      ` avg(valid) ${stats.avg ?? 0}`,
      ` active ${countActiveSensors(pressureData)}`
    ].join(' | ');

    return [header, formatPressureData(pressureData)].join('\n');
  }

  function getOrderedEntries(entries) {
    return Array.from(entries.values()).sort((leftEntry, rightEntry) => {
      const orderDelta = getDeviceOrder(leftEntry.device) - getDeviceOrder(rightEntry.device);
      if (orderDelta !== 0) {
        return orderDelta;
      }

      return String(leftEntry.device || '').localeCompare(String(rightEntry.device || ''), 'zh-CN');
    });
  }

  function createRawDataPanel({
    streamElementId = 'raw-data-stream',
    locale = 'zh-CN',
    emptyMessage = '等待手部触觉原始数据...'
  } = {}) {
    const streamElement = document.getElementById(streamElementId);
    const latestEntries = new Map();
    let renderFrameId = null;

    function cancelScheduledRender() {
      if (renderFrameId === null) {
        return;
      }

      global.cancelAnimationFrame(renderFrameId);
      renderFrameId = null;
    }

    function scheduleRender() {
      if (renderFrameId !== null) {
        return;
      }

      renderFrameId = global.requestAnimationFrame(() => {
        renderFrameId = null;
        render();
      });
    }

    function render() {
      if (!streamElement) {
        return;
      }

      const orderedEntries = getOrderedEntries(latestEntries);

      streamElement.textContent = orderedEntries.length > 0
        ? orderedEntries.map((entry) => formatEntry(entry)).join('\n\n')
        : emptyMessage;
    }

    function append(data) {
      if (!streamElement || !data) {
        return;
      }

      const rawEntry = {
        formattedTimestamp: getFormattedTimestamp(data.timestamp, locale),
        ...data
      };

      latestEntries.set(getDeviceKey(rawEntry.device, latestEntries.size), rawEntry);
      scheduleRender();
    }

    function clear() {
      latestEntries.clear();
      cancelScheduledRender();
      render();
    }

    render();

    return {
      append,
      clear,
      getEntries() {
        return getOrderedEntries(latestEntries);
      }
    };
  }

  global.RawDataPanel = {
    createRawDataPanel
  };
})(window);