// 回放页主逻辑：会话列表拉取、时间轴控制、DJI 视频解码、
// 触觉热力图 / Manus 骨骼 / Vive Tracker 同步回放与全屏切换。
(function attachReplayApp() {
  const DEFAULT_SESSION_ID = 'data_029';
  const VIDEO_ROLES = ['head', 'left', 'right'];
  const VIDEO_LABELS = {
    head: '\u5934\u90e8\u76f8\u673a',
    left: '\u5de6\u624b\u8155\u76f8\u673a',
    right: '\u53f3\u624b\u8155\u76f8\u673a'
  };
  const CAMERA_VIVE_ROLES = {
    head: 'head',
    left: 'left_wrist',
    right: 'right_wrist'
  };
  const MEDIA_SYNC_TOLERANCE_SEC = 0.08;
  const HAND_COLORS = {
    left: '#54b7ff',
    right: '#ff7a7a'
  };
  const HAND_SKIN_STYLES = {
    left: {
      fill: 'rgba(90, 178, 255, 0.2)',
      core: 'rgba(188, 228, 255, 0.16)',
      edge: 'rgba(84, 183, 255, 0.46)'
    },
    right: {
      fill: 'rgba(255, 126, 126, 0.2)',
      core: 'rgba(255, 214, 214, 0.16)',
      edge: 'rgba(255, 122, 122, 0.46)'
    }
  };
  const HEAD_TRACKER_COLOR = '#5fe08d';
  const USE_ORTHOGRAPHIC_CAMERA = true;
  const MANUS_DASHBOARD_MIRROR_X = true;
  const MANUS_DASHBOARD_VIEW_YAW = 0;
  const THREE_SCENE_SCALE = 2.15;
  const FORCE_2D_HAND_RENDERER = new URLSearchParams(window.location.search).get('renderer') === '2d';
  const FINGER_ORDER = ['thumb', 'index', 'middle', 'ring', 'pinky'];
  const AXIS_COLORS = {
    x: '#ff6f6f',
    y: '#66e694',
    z: '#69bfff'
  };
  const FINGER_COLORS = {
    thumb: '#ffd166',
    index: '#52d6ff',
    middle: '#7cf083',
    ring: '#c8a2ff',
    pinky: '#ff8fc7'
  };
  const FINGER_LABELS = {
    thumb: 'Thumb',
    index: 'Index',
    middle: 'Middle',
    ring: 'Ring',
    pinky: 'Pinky'
  };

  const els = {};
  const state = {
    sessions: [],
    data: null,
    series: null,
    currentT: 0,
    durationSec: 0,
    isPlaying: false,
    speed: 1,
    lastAnimationMs: 0,
    rafId: 0,
    expandedPanel: null,
    threeHandRenderer: null,
    handRenderers: null,
    view3d: {
      yaw: MANUS_DASHBOARD_VIEW_YAW,
      pitch: 0.16,
      distance: 2.45,
      isDragging: false,
      lastX: 0,
      lastY: 0
    }
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function cacheElements() {
    Object.assign(els, {
      sessionSelect: byId('sessionSelect'),
      refreshButton: byId('refreshButton'),
      playButton: byId('playButton'),
      timeRange: byId('timeRange'),
      timeReadout: byId('timeReadout'),
      speedSelect: byId('speedSelect'),
      dataReadout: byId('dataReadout'),
      handDataCanvas: byId('handDataCanvas'),
      panelBackdrop: document.querySelector('[data-panel-backdrop]'),
      videos: {
        head: byId('headVideo'),
        left: byId('leftVideo'),
        right: byId('rightVideo')
      },
      empties: {
        head: byId('headEmpty'),
        left: byId('leftEmpty'),
        right: byId('rightEmpty')
      },
      statuses: {
        head: byId('headStatus'),
        left: byId('leftStatus'),
        right: byId('rightStatus')
      }
    });
  }

  async function fetchJson(url) {
    const response = await fetch(url, { cache: 'no-store' });
    const payload = await response.json();
    if (!response.ok || !payload.ok) {
      throw new Error(payload.error || `\u8bf7\u6c42\u5931\u8d25: ${response.status}`);
    }
    return payload;
  }

  function formatTime(seconds) {
    const safeSeconds = Number.isFinite(seconds) ? Math.max(0, seconds) : 0;
    const minutes = Math.floor(safeSeconds / 60);
    const wholeSeconds = Math.floor(safeSeconds % 60);
    const ms = Math.floor((safeSeconds - Math.floor(safeSeconds)) * 1000);
    return `${String(minutes).padStart(2, '0')}:${String(wholeSeconds).padStart(2, '0')}.${String(ms).padStart(3, '0')}`;
  }

  function setStatus(text) {
    els.dataReadout.textContent = text;
  }

  function updateMediaPlaybackRates() {
    for (const video of Object.values(els.videos)) {
      video.playbackRate = state.speed;
    }
  }

  function setPlaying(isPlaying) {
    state.isPlaying = isPlaying;
    updateMediaPlaybackRates();

    if (isPlaying) {
      syncMedia(state.currentT, true);
    }
    els.playButton.textContent = isPlaying ? '\u6682\u505c' : '\u64ad\u653e';

    for (const video of Object.values(els.videos)) {
      if (!video.src) {
        continue;
      }
      if (isPlaying) {
        video.play().catch(() => {});
      } else {
        video.pause();
      }
    }

    if (isPlaying) {
      state.lastAnimationMs = performance.now();
      state.rafId = requestAnimationFrame(animationLoop);
    } else if (state.rafId) {
      cancelAnimationFrame(state.rafId);
      state.rafId = 0;
    }
  }

  function animationLoop(nowMs) {
    if (!state.isPlaying) {
      return;
    }

    const elapsedSec = Math.max(0, (nowMs - state.lastAnimationMs) / 1000);
    state.lastAnimationMs = nowMs;
    const mediaClockT = getMediaClockSessionTime();
    const nextT = mediaClockT ?? (state.currentT + elapsedSec * state.speed);
    if (nextT >= state.durationSec) {
      renderAt(state.durationSec, { hardSyncMedia: true });
      setPlaying(false);
      return;
    }

    renderAt(nextT);
    state.rafId = requestAnimationFrame(animationLoop);
  }

  function lowerBound(records, t) {
    let lo = 0;
    let hi = records.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (records[mid].t < t) {
        lo = mid + 1;
      } else {
        hi = mid;
      }
    }
    return lo;
  }

  function nearestRecord(records, t, maxGapSec = Number.POSITIVE_INFINITY) {
    if (!Array.isArray(records) || records.length === 0) {
      return null;
    }

    const idx = lowerBound(records, t);
    const candidates = [];
    if (idx < records.length) candidates.push(records[idx]);
    if (idx > 0) candidates.push(records[idx - 1]);
    let best = null;
    let bestGap = Number.POSITIVE_INFINITY;
    for (const candidate of candidates) {
      const gap = Math.abs(candidate.t - t);
      if (gap < bestGap) {
        best = candidate;
        bestGap = gap;
      }
    }
    return bestGap <= maxGapSec ? best : null;
  }

  function splitBy(records, keyGetter) {
    const result = {};
    for (const record of records || []) {
      const key = keyGetter(record);
      if (!key) {
        continue;
      }
      if (!result[key]) {
        result[key] = [];
      }
      result[key].push(record);
    }
    for (const recordsForKey of Object.values(result)) {
      recordsForKey.sort((a, b) => a.t - b.t);
    }
    return result;
  }

  function normalizeHandKey(value) {
    const key = String(value || '').trim().toLowerCase();
    if (key === 'left' || key === 'l') return 'left';
    if (key === 'right' || key === 'r') return 'right';
    return '';
  }

  function inferHandFromBones(record) {
    let leftCount = 0;
    let rightCount = 0;
    for (const bone of record?.bones || []) {
      const name = String(bone?.name || '').toLowerCase();
      if (/^(l|left)[_.-]/.test(name)) {
        leftCount += 1;
      } else if (/^(r|right)[_.-]/.test(name)) {
        rightCount += 1;
      }
    }
    if (leftCount > rightCount) return 'left';
    if (rightCount > leftCount) return 'right';
    return normalizeHandKey(record?.hand);
  }

  function isCoreTrackerStreamRecord(record) {
    const source = String(record?.source || '').toLowerCase();
    const pipeline = String(record?.pipeline || '').toLowerCase();
    return source === 'manus_core_tracker_stream' || pipeline === 'manus_tracker_stream';
  }

  function prepareSeries(data) {
    const manusByHand = splitBy(data.streams.manus, inferHandFromBones);
    const viveByRole = splitBy(data.streams.vive, (record) => record.role);
    return {
      tactileLeft: data.streams.tactile.left || [],
      tactileRight: data.streams.tactile.right || [],
      manusByHand,
      viveByRole,
      dji: data.streams.dji || {}
    };
  }

  function pressureStats(record) {
    const values = Array.isArray(record?.pressureData) ? record.pressureData : [];
    if (values.length === 0) {
      return { max: 0, mean: 0, active: 0 };
    }

    let max = 0;
    let sum = 0;
    let active = 0;
    for (const raw of values) {
      const value = Number(raw);
      if (!Number.isFinite(value)) {
        continue;
      }
      max = Math.max(max, value);
      sum += value;
      if (value > 0) {
        active += 1;
      }
    }
    return {
      max,
      mean: sum / values.length,
      active
    };
  }

  function setVideo(role, entry) {
    const video = els.videos[role];
    const empty = els.empties[role];
    const status = els.statuses[role];
    const url = entry?.videoUrl || entry?.url || null;

    if (url) {
      video.src = url;
      video.load();
      empty.classList.add('is-hidden');
      status.textContent = entry.timeline?.length
        ? `${entry.timeline.length} \u5e27\u65f6\u95f4\u6233`
        : '\u6709\u89c6\u9891\uff0c\u672a\u5bf9\u9f50\u65f6\u95f4\u6233';
    } else {
      video.removeAttribute('src');
      video.load();
      empty.classList.remove('is-hidden');
      status.textContent = '\u65e0\u89c6\u9891';
    }
  }

  function mapSessionTimeToVideoTime(entry, t) {
    const timeline = entry?.timeline || [];
    if (timeline.length === 0) {
      return t;
    }

    const idx = lowerBound(timeline, t);
    const left = idx > 0 ? timeline[idx - 1] : timeline[0];
    const right = idx < timeline.length ? timeline[idx] : timeline[timeline.length - 1];
    const leftVideoTime = Number.isFinite(left.videoPtsS) ? left.videoPtsS : left.frameIndex / 60;
    const rightVideoTime = Number.isFinite(right.videoPtsS) ? right.videoPtsS : right.frameIndex / 60;

    if (!left || !right || left === right || right.t === left.t) {
      return Number.isFinite(leftVideoTime) ? leftVideoTime : t;
    }

    const alpha = Math.min(1, Math.max(0, (t - left.t) / (right.t - left.t)));
    return leftVideoTime + alpha * (rightVideoTime - leftVideoTime);
  }

  function videoTimeOf(frame) {
    return Number.isFinite(frame?.videoPtsS) ? frame.videoPtsS : frame?.frameIndex / 60;
  }

  function lowerBoundVideoTime(records, videoTime) {
    let lo = 0;
    let hi = records.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (videoTimeOf(records[mid]) < videoTime) {
        lo = mid + 1;
      } else {
        hi = mid;
      }
    }
    return lo;
  }

  function mapVideoTimeToSessionTime(entry, videoTime) {
    const timeline = entry?.timeline || [];
    if (timeline.length === 0) {
      return videoTime;
    }

    const idx = lowerBoundVideoTime(timeline, videoTime);
    const left = idx > 0 ? timeline[idx - 1] : timeline[0];
    const right = idx < timeline.length ? timeline[idx] : timeline[timeline.length - 1];
    const leftVideoTime = videoTimeOf(left);
    const rightVideoTime = videoTimeOf(right);

    if (!left || !right || left === right || rightVideoTime === leftVideoTime) {
      return Number.isFinite(left?.t) ? left.t : videoTime;
    }

    const alpha = Math.min(1, Math.max(0, (videoTime - leftVideoTime) / (rightVideoTime - leftVideoTime)));
    return left.t + alpha * (right.t - left.t);
  }

  function getMediaClockSessionTime() {
    for (const role of VIDEO_ROLES) {
      const video = els.videos[role];
      const entry = state.series?.dji?.[role];
      if (!video?.src || !entry || video.readyState < 1) {
        continue;
      }

      const sessionTime = mapVideoTimeToSessionTime(entry, video.currentTime);
      if (Number.isFinite(sessionTime)) {
        return sessionTime;
      }
    }

    return null;
  }

  function syncMedia(t, hard = false) {
    for (const role of VIDEO_ROLES) {
      const video = els.videos[role];
      const entry = state.series?.dji?.[role];
      if (!video || !video.src || !entry) {
        continue;
      }

      const mappedTime = mapSessionTimeToVideoTime(entry, t);
      if (Number.isFinite(mappedTime) && (hard || Math.abs(video.currentTime - mappedTime) > MEDIA_SYNC_TOLERANCE_SEC)) {
        try {
          video.currentTime = Math.max(0, mappedTime);
        } catch (_) {}
      }
    }

  }

  function renderTactile(t) {
    const left = nearestRecord(state.series.tactileLeft, t, 0.35);
    const right = nearestRecord(state.series.tactileRight, t, 0.35);

    if (left) {
      state.handRenderers.left.render(left.pressureData);
    }
    if (right) {
      state.handRenderers.right.render(right.pressureData);
    }

    return { left, right };
  }

  function finitePosition(pos) {
    if (!Array.isArray(pos) || pos.length < 3) {
      return null;
    }
    const x = Number(pos[0]);
    const y = Number(pos[1]);
    const z = Number(pos[2]);
    return Number.isFinite(x) && Number.isFinite(y) && Number.isFinite(z) ? { x, y, z } : null;
  }

  function boneOrder(name) {
    const lower = String(name || '').toLowerCase();
    if (lower.includes('hand') || lower.includes('wrist')) return 0;
    if (lower.includes('metacarpal')) return 1;
    if (lower.includes('proximal')) return 2;
    if (lower.includes('intermediate')) return 3;
    if (lower.includes('distal')) return 4;
    if (lower.includes('tip')) return 5;
    const match = /(?:_|\.)(\d+)/.exec(lower);
    if (match) return Number.parseInt(match[1], 10) + 1;
    return 9;
  }

  function fingerKey(name) {
    const lower = String(name || '').toLowerCase();
    if (lower.includes('thumb')) return 'thumb';
    if (lower.includes('index')) return 'index';
    if (lower.includes('middle')) return 'middle';
    if (lower.includes('ring')) return 'ring';
    if (lower.includes('pinky') || lower.includes('little')) return 'pinky';
    if (lower.includes('hand') || lower.includes('wrist')) return 'wrist';
    return '';
  }

  function collectHandPoints(record) {
    const groups = {};
    for (const bone of record?.bones || []) {
      const pos = finitePosition(bone.pos);
      const key = fingerKey(bone.name);
      if (!pos || !key) {
        continue;
      }
      if (!groups[key]) {
        groups[key] = [];
      }
      groups[key].push({
        name: bone.name,
        order: boneOrder(bone.name),
        x: pos.x,
        y: pos.y,
        z: pos.z
      });
    }

    for (const key of Object.keys(groups)) {
      groups[key].sort((a, b) => a.order - b.order || String(a.name).localeCompare(String(b.name)));
    }
    return groups;
  }

  function clonePoint3(point, fallback = { x: 0, y: 0, z: 0 }) {
    if (!point) {
      return { ...fallback };
    }
    return {
      x: Number.isFinite(point.x) ? point.x : fallback.x,
      y: Number.isFinite(point.y) ? point.y : fallback.y,
      z: Number.isFinite(point.z) ? point.z : fallback.z
    };
  }

  function pointDistance(a, b) {
    const dx = a.x - b.x;
    const dy = a.y - b.y;
    const dz = a.z - b.z;
    return Math.sqrt(dx * dx + dy * dy + dz * dz);
  }

  function buildHandChains(record, handSide) {
    const groups = collectHandPoints(record);
    const wristRaw = groups.wrist?.[0] || null;
    const firstRawPoint = wristRaw || Object.values(groups).flat()[0] || null;
    const wrist = clonePoint3(firstRawPoint, handSide === 'left' ? { x: -0.1, y: 0, z: 0 } : { x: 0.1, y: 0, z: 0 });
    const chains = [];

    for (const finger of FINGER_ORDER) {
      const rawGroup = groups[finger] || [];
      if (rawGroup.length === 0) {
        continue;
      }

      const chain = [wrist, ...rawGroup.map((point) => clonePoint3(point))];

      chains.push({
        finger,
        chain,
        color: FINGER_COLORS[finger] || (HAND_COLORS[handSide] || '#ffffff')
      });
    }

    return {
      handSide,
      wrist,
      chains,
      points: [wrist, ...chains.flatMap((entry) => entry.chain)]
    };
  }

  function trackerPoint(record) {
    const pos = record?.position || {};
    const x = Number(pos.x);
    const y = Number(pos.y);
    const z = Number(pos.z);
    if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(z)) {
      return null;
    }
    return { x, y, z };
  }

  function trackerRecordsForRole(role) {
    const records = state.series?.viveByRole?.[role] || [];
    return records.filter(isCoreTrackerStreamRecord);
  }

  function nearestTrackerRecord(role, t, maxGapSec = 0.35) {
    return nearestRecord(trackerRecordsForRole(role), t, maxGapSec);
  }

  function collectScenePoints(leftScene, rightScene, trackerEntries = []) {
    return [
      ...(leftScene?.points || []),
      ...(rightScene?.points || []),
      ...trackerEntries.map((entry) => entry.point).filter(Boolean)
    ];
  }

  function computeSceneFit(points) {
    if (!points.length) {
      return {
        center: { x: 0, y: 0, z: 0 },
        scale: 1
      };
    }

    const min = {
      x: Math.min(...points.map((p) => p.x)),
      y: Math.min(...points.map((p) => p.y)),
      z: Math.min(...points.map((p) => p.z))
    };
    const max = {
      x: Math.max(...points.map((p) => p.x)),
      y: Math.max(...points.map((p) => p.y)),
      z: Math.max(...points.map((p) => p.z))
    };
    const span = Math.max(max.x - min.x, max.y - min.y, max.z - min.z, 0.12);
    return {
      center: {
        x: (min.x + max.x) / 2,
        y: (min.y + max.y) / 2,
        z: (min.z + max.z) / 2
      },
      scale: span * 1.08
    };
  }

  function makeThreeMaterial(THREE, color, options = {}) {
    return new THREE.MeshStandardMaterial({
      color,
      emissive: color,
      emissiveIntensity: options.emissiveIntensity ?? 0.14,
      roughness: options.roughness ?? 0.72,
      metalness: options.metalness ?? 0.02,
      transparent: options.opacity < 1,
      opacity: options.opacity ?? 1,
      side: options.side ?? THREE.FrontSide,
      depthWrite: options.depthWrite ?? true
    });
  }

  function createThreeHandMaterials(THREE) {
    return {
      skin: {
        left: makeThreeMaterial(THREE, '#2670a7', {
          emissiveIntensity: 0.12,
          opacity: 0.56,
          side: THREE.DoubleSide,
          depthWrite: false
        }),
        right: makeThreeMaterial(THREE, '#b54a4a', {
          emissiveIntensity: 0.12,
          opacity: 0.56,
          side: THREE.DoubleSide,
          depthWrite: false
        })
      },
      side: {
        left: makeThreeMaterial(THREE, HAND_COLORS.left, { emissiveIntensity: 0.2 }),
        right: makeThreeMaterial(THREE, HAND_COLORS.right, { emissiveIntensity: 0.2 })
      },
      fingers: Object.fromEntries(FINGER_ORDER.map((finger) => [
        finger,
        makeThreeMaterial(THREE, FINGER_COLORS[finger] || '#ffffff', {
          emissiveIntensity: finger === 'thumb' ? 0.26 : 0.18,
          roughness: 0.62
        })
      ])),
      trackers: {
        left_wrist: makeThreeMaterial(THREE, HAND_COLORS.left, { emissiveIntensity: 0.34 }),
        right_wrist: makeThreeMaterial(THREE, HAND_COLORS.right, { emissiveIntensity: 0.34 }),
        head: makeThreeMaterial(THREE, HEAD_TRACKER_COLOR, { emissiveIntensity: 0.34 })
      },
      axes: {
        x: makeThreeMaterial(THREE, AXIS_COLORS.x, { emissiveIntensity: 0.28 }),
        y: makeThreeMaterial(THREE, AXIS_COLORS.y, { emissiveIntensity: 0.28 }),
        z: makeThreeMaterial(THREE, AXIS_COLORS.z, { emissiveIntensity: 0.28 })
      },
      link: makeThreeMaterial(THREE, '#d8e2de', {
        emissiveIntensity: 0.08,
        opacity: 0.48,
        depthWrite: false
      })
    };
  }

  function initThreeHandRenderer() {
    const THREE = window.THREE;
    const canvas = els.handDataCanvas;
    if (FORCE_2D_HAND_RENDERER || !THREE || !canvas) {
      return null;
    }

    try {
      const renderer = new THREE.WebGLRenderer({
        canvas,
        antialias: true,
        alpha: false,
        powerPreference: 'high-performance'
      });
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      renderer.setClearColor(0x020606, 1);
      if ('outputColorSpace' in renderer && THREE.SRGBColorSpace) {
        renderer.outputColorSpace = THREE.SRGBColorSpace;
      }

      const scene = new THREE.Scene();
      scene.fog = new THREE.Fog(0x020606, 5.2, 9.4);

      const camera = new THREE.OrthographicCamera(-1, 1, 1, -1, 0.01, 100);
      const root = new THREE.Group();
      scene.add(root);

      const ambient = new THREE.AmbientLight(0xffffff, 0.62);
      const key = new THREE.DirectionalLight(0xffffff, 1.12);
      key.position.set(2.2, 3.4, 3.1);
      const rim = new THREE.DirectionalLight(0x76ffe1, 0.36);
      rim.position.set(-3.2, 1.8, -2.8);
      scene.add(ambient, key, rim);

      const runtime = {
        enabled: true,
        THREE,
        renderer,
        scene,
        camera,
        root,
        width: 0,
        height: 0,
        geometries: {
          sphere: new THREE.SphereGeometry(1, 24, 16),
          cylinder: new THREE.CylinderGeometry(1, 1, 1, 24, 1, true)
        },
        materials: createThreeHandMaterials(THREE)
      };

      return runtime;
    } catch (error) {
      console.warn('Three.js hand renderer disabled:', error);
      return null;
    }
  }

  function disposeThreeNode(node) {
    if (typeof node.userData?.disposeTransient === 'function') {
      node.userData.disposeTransient();
    }
    if (node.children?.length) {
      node.children.forEach(disposeThreeNode);
    }
  }

  function clearThreeGroup(group) {
    while (group.children.length) {
      const child = group.children[group.children.length - 1];
      group.remove(child);
      disposeThreeNode(child);
    }
  }

  function threePoint(point, fit, THREE) {
    const view = state.view3d;
    const normalized = {
      x: (point.x - fit.center.x) / fit.scale,
      y: (point.y - fit.center.y) / fit.scale,
      z: (point.z - fit.center.z) / fit.scale
    };
    if (MANUS_DASHBOARD_MIRROR_X) {
      normalized.x = -normalized.x;
    }

    const cy = Math.cos(view.yaw);
    const sy = Math.sin(view.yaw);
    const cp = Math.cos(view.pitch);
    const sp = Math.sin(view.pitch);
    const x1 = cy * normalized.x + sy * normalized.z;
    const z1 = -sy * normalized.x + cy * normalized.z;
    const y1 = cp * normalized.y - sp * z1;
    const z2 = sp * normalized.y + cp * z1;

    return new THREE.Vector3(
      x1 * THREE_SCENE_SCALE,
      y1 * THREE_SCENE_SCALE,
      z2 * THREE_SCENE_SCALE
    );
  }

  function updateThreeCamera(runtime, rect) {
    const { THREE, camera, renderer } = runtime;
    const width = Math.max(1, Math.round(rect.width));
    const height = Math.max(1, Math.round(rect.height));
    const aspect = width / height;
    const minSide = Math.max(1, Math.min(width, height));
    const zoomFactor = Math.max(0.68, Math.min(1.8, state.view3d.distance / 2.45));
    const viewSize = (height / minSide) * (THREE_SCENE_SCALE / 0.78) * zoomFactor;
    if (runtime.width !== width || runtime.height !== height) {
      renderer.setSize(width, height, false);
      runtime.width = width;
      runtime.height = height;
    }

    camera.left = -viewSize * aspect / 2;
    camera.right = viewSize * aspect / 2;
    camera.top = viewSize / 2;
    camera.bottom = -viewSize / 2;

    camera.position.set(0, 0, 7);
    camera.lookAt(new THREE.Vector3(0, 0, 0));
    camera.updateProjectionMatrix();
  }

  function makeThreeTextSprite(runtime, text, color, height = 0.1) {
    const { THREE } = runtime;
    const canvas = document.createElement('canvas');
    const ctx = canvas.getContext('2d');
    const fontSize = 30;
    ctx.font = `700 ${fontSize}px Microsoft YaHei UI, Arial, sans-serif`;
    const textWidth = Math.ceil(ctx.measureText(text).width);
    canvas.width = Math.max(96, textWidth + 32);
    canvas.height = 52;
    ctx.font = `700 ${fontSize}px Microsoft YaHei UI, Arial, sans-serif`;
    ctx.fillStyle = 'rgba(2,6,6,0.72)';
    ctx.strokeStyle = color;
    ctx.lineWidth = 3;
    ctx.beginPath();
    if (typeof ctx.roundRect === 'function') {
      ctx.roundRect(2, 2, canvas.width - 4, canvas.height - 4, 12);
    } else {
      ctx.rect(2, 2, canvas.width - 4, canvas.height - 4);
    }
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = color;
    ctx.fillText(text, 16, 36);

    const texture = new THREE.CanvasTexture(canvas);
    const material = new THREE.SpriteMaterial({
      map: texture,
      transparent: true,
      depthTest: false,
      depthWrite: false
    });
    const sprite = new THREE.Sprite(material);
    sprite.scale.set((canvas.width / canvas.height) * height, height, 1);
    sprite.userData.disposeTransient = () => {
      texture.dispose();
      material.dispose();
    };
    return sprite;
  }

  function addThreeLabel(runtime, group, text, color, position, height = 0.1) {
    const sprite = makeThreeTextSprite(runtime, text, color, height);
    sprite.position.copy(position);
    group.add(sprite);
    return sprite;
  }

  function addThreeSegmentVector(runtime, group, start, end, radius, material) {
    const { THREE, geometries } = runtime;
    const delta = new THREE.Vector3().subVectors(end, start);
    const length = delta.length();
    if (length < 0.0001) {
      return null;
    }

    const mesh = new THREE.Mesh(geometries.cylinder, material);
    mesh.position.copy(start).add(end).multiplyScalar(0.5);
    mesh.scale.set(radius, length, radius);
    mesh.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), delta.normalize());
    group.add(mesh);
    return mesh;
  }

  function addThreeLineSegments(runtime, group, positions, color, opacity = 0.36) {
    if (!positions.length) {
      return null;
    }

    const { THREE } = runtime;
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.Float32BufferAttribute(positions, 3));
    const material = new THREE.LineBasicMaterial({
      color,
      transparent: true,
      opacity,
      depthWrite: false,
      depthTest: false
    });
    const lines = new THREE.LineSegments(geometry, material);
    lines.userData.disposeTransient = () => {
      geometry.dispose();
      material.dispose();
    };
    group.add(lines);
    return lines;
  }

  function addThreeSphere(runtime, group, position, radius, material) {
    const mesh = new runtime.THREE.Mesh(runtime.geometries.sphere, material);
    mesh.position.copy(position);
    mesh.scale.setScalar(radius);
    group.add(mesh);
    return mesh;
  }

  function addThreePalm(runtime, group, handScene, fit) {
    const { THREE, materials } = runtime;
    const bases = FINGER_ORDER
      .map((finger) => fingerBasePoint(handScene, finger))
      .filter(Boolean);
    if (!handScene?.wrist || bases.length < 3) {
      return;
    }

    const points = [handScene.wrist, ...bases].map((point) => threePoint(point, fit, THREE));
    const center = points.reduce((sum, point) => sum.add(point), new THREE.Vector3()).multiplyScalar(1 / points.length);
    const vertices = [];
    for (let i = 0; i < points.length; i++) {
      const next = points[(i + 1) % points.length];
      vertices.push(
        center.x, center.y, center.z,
        points[i].x, points[i].y, points[i].z,
        next.x, next.y, next.z
      );
    }

    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.Float32BufferAttribute(vertices, 3));
    geometry.computeVertexNormals();

    const mesh = new THREE.Mesh(geometry, materials.skin[handScene.handSide]);
    mesh.userData.disposeTransient = () => geometry.dispose();
    group.add(mesh);

    addThreeSphere(runtime, group, center, 0.055, materials.skin[handScene.handSide]);
  }

  function addThreeHand(runtime, handScene, fit) {
    if (!handScene?.chains?.length) {
      return;
    }

    const { THREE, root, materials } = runtime;
    const group = new THREE.Group();
    root.add(group);

    addThreePalm(runtime, group, handScene, fit);

    for (const entry of handScene.chains) {
      const material = materials.fingers[entry.finger] || materials.side[handScene.handSide];
      for (let i = 1; i < entry.chain.length; i++) {
        const start = threePoint(entry.chain[i - 1], fit, THREE);
        const end = threePoint(entry.chain[i], fit, THREE);
        const progress = i / Math.max(1, entry.chain.length - 1);
        const baseRadius = entry.finger === 'thumb' ? 0.031 : 0.026;
        const radius = Math.max(0.012, baseRadius - progress * 0.012);
        addThreeSegmentVector(runtime, group, start, end, radius, material);
      }

      entry.chain.forEach((point, index) => {
        const progress = index / Math.max(1, entry.chain.length - 1);
        const radius = Math.max(0.018, 0.038 - progress * 0.016);
        addThreeSphere(runtime, group, threePoint(point, fit, THREE), radius, material);
      });

      if (entry.finger === 'thumb') {
        const tip = entry.chain[entry.chain.length - 1];
        if (tip) {
          const labelPosition = threePoint(tip, fit, THREE).add(new THREE.Vector3(0.05, 0.06, 0));
          addThreeLabel(runtime, group, 'Thumb', FINGER_COLORS.thumb, labelPosition, 0.09);
        }
      }
    }

    const wristPosition = threePoint(handScene.wrist, fit, THREE);
    addThreeSphere(runtime, group, wristPosition, 0.052, materials.side[handScene.handSide]);
    addThreeLabel(
      runtime,
      group,
      handScene.handSide === 'left' ? 'Left' : 'Right',
      HAND_COLORS[handScene.handSide],
      wristPosition.clone().add(new THREE.Vector3(0.08, 0.1, 0)),
      0.11
    );
  }

  function addThreeTracker(runtime, marker, fit) {
    if (!marker?.point) {
      return;
    }

    const { THREE, root, materials } = runtime;
    const point = threePoint(marker.point, fit, THREE);
    const material = materials.trackers[marker.role] || materials.link;
    addThreeSphere(runtime, root, point, marker.role === 'head' ? 0.06 : 0.048, material);
    addThreeLabel(runtime, root, marker.label, marker.color, point.clone().add(new THREE.Vector3(0.08, 0.06, 0)), 0.1);

    if (marker.anchor && pointDistance(marker.anchor, marker.point) > 0.003) {
      addThreeSegmentVector(runtime, root, threePoint(marker.anchor, fit, THREE), point, 0.006, materials.link);
    }
  }

  function addThreeGridAndAxes(runtime, scenePoints, fit) {
    const { THREE, root, materials } = runtime;
    const y = fit.center.y - fit.scale * 0.55;
    const range = fit.scale * 0.82;
    const minorPositions = [];
    const majorPositions = [];

    function pushProjectedLine(target, a, b) {
      const pa = threePoint(a, fit, THREE);
      const pb = threePoint(b, fit, THREE);
      target.push(pa.x, pa.y, pa.z, pb.x, pb.y, pb.z);
    }

    for (let i = -6; i <= 6; i++) {
      const isMajor = i === 0 || Math.abs(i) === 3 || Math.abs(i) === 6;
      const target = isMajor ? majorPositions : minorPositions;
      pushProjectedLine(
        target,
        { x: fit.center.x - range, y, z: fit.center.z + (range * i) / 6 },
        { x: fit.center.x + range, y, z: fit.center.z + (range * i) / 6 }
      );
      pushProjectedLine(
        target,
        { x: fit.center.x + (range * i) / 6, y, z: fit.center.z - range },
        { x: fit.center.x + (range * i) / 6, y, z: fit.center.z + range }
      );
    }

    addThreeLineSegments(runtime, root, minorPositions, 0x26403b, 0.32);
    addThreeLineSegments(runtime, root, majorPositions, 0x4c6e66, 0.58);

    const originRaw = {
      x: fit.center.x - fit.scale * 0.45,
      y: fit.center.y - fit.scale * 0.45,
      z: fit.center.z - fit.scale * 0.45
    };
    const axisLength = fit.scale * 0.22;
    const origin = threePoint(originRaw, fit, THREE);
    const xEnd = threePoint({ ...originRaw, x: originRaw.x + axisLength }, fit, THREE);
    const yEnd = threePoint({ ...originRaw, y: originRaw.y + axisLength }, fit, THREE);
    const zEnd = threePoint({ ...originRaw, z: originRaw.z + axisLength }, fit, THREE);

    addThreeSegmentVector(runtime, root, origin, xEnd, 0.008, materials.axes.x);
    addThreeSegmentVector(runtime, root, origin, yEnd, 0.008, materials.axes.y);
    addThreeSegmentVector(runtime, root, origin, zEnd, 0.008, materials.axes.z);
    addThreeLabel(runtime, root, 'X', AXIS_COLORS.x, xEnd.clone().add(new THREE.Vector3(0.06, 0, 0)), 0.075);
    addThreeLabel(runtime, root, 'Y', AXIS_COLORS.y, yEnd.clone().add(new THREE.Vector3(0, 0.06, 0)), 0.075);
    addThreeLabel(runtime, root, 'Z', AXIS_COLORS.z, zEnd.clone().add(new THREE.Vector3(0.02, -0.02, 0)), 0.075);
  }

  function renderThreeHandData(leftScene, rightScene, viveMarkers, scenePoints) {
    const runtime = state.threeHandRenderer;
    if (!runtime?.enabled) {
      return false;
    }

    const rect = els.handDataCanvas.getBoundingClientRect();
    updateThreeCamera(runtime, rect);
    clearThreeGroup(runtime.root);

    if (scenePoints.length === 0) {
      addThreeLabel(runtime, runtime.root, 'No Manus / tracker data', 'rgba(235,244,241,0.82)', new runtime.THREE.Vector3(-0.32, 0, 0), 0.12);
      runtime.renderer.render(runtime.scene, runtime.camera);
      return true;
    }

    const fit = computeSceneFit(scenePoints);
    addThreeGridAndAxes(runtime, scenePoints, fit);
    addThreeHand(runtime, leftScene, fit);
    addThreeHand(runtime, rightScene, fit);
    addThreeTracker(runtime, viveMarkers.left_wrist, fit);
    addThreeTracker(runtime, viveMarkers.right_wrist, fit);
    addThreeTracker(runtime, viveMarkers.head, fit);
    runtime.renderer.render(runtime.scene, runtime.camera);
    return true;
  }

  function project3(point, fit, viewport) {
    const view = state.view3d;
    const normalized = {
      x: (point.x - fit.center.x) / fit.scale,
      y: (point.y - fit.center.y) / fit.scale,
      z: (point.z - fit.center.z) / fit.scale
    };
    if (MANUS_DASHBOARD_MIRROR_X) {
      normalized.x = -normalized.x;
    }
    const cy = Math.cos(view.yaw);
    const sy = Math.sin(view.yaw);
    const cp = Math.cos(view.pitch);
    const sp = Math.sin(view.pitch);
    const x1 = cy * normalized.x + sy * normalized.z;
    const z1 = -sy * normalized.x + cy * normalized.z;
    const y1 = cp * normalized.y - sp * z1;
    const z2 = sp * normalized.y + cp * z1;
    const depth = Math.max(0.18, view.distance + z2);
    const size = Math.min(viewport.w, viewport.h);
    if (USE_ORTHOGRAPHIC_CAMERA) {
      const orthographicScale = size * 0.78;
      return {
        x: viewport.x + viewport.w / 2 + x1 * orthographicScale,
        y: viewport.y + viewport.h / 2 - y1 * orthographicScale,
        depth,
        pointScale: 1,
        z: z2
      };
    }

    const perspective = size * 1.65 / depth;

    return {
      x: viewport.x + viewport.w / 2 + x1 * perspective,
      y: viewport.y + viewport.h / 2 - y1 * perspective,
      depth,
      pointScale: 3.2 / depth,
      z: z2
    };
  }

  function drawLine3(ctx, a, b, fit, viewport, color, width = 2) {
    const pa = project3(a, fit, viewport);
    const pb = project3(b, fit, viewport);
    const alpha = Math.max(0.62, Math.min(1, 1.12 - (pa.depth + pb.depth) * 0.06));
    ctx.save();
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    ctx.globalAlpha = 0.28;
    ctx.strokeStyle = 'rgba(0,0,0,0.72)';
    ctx.lineWidth = width + 2.8;
    ctx.beginPath();
    ctx.moveTo(pa.x, pa.y);
    ctx.lineTo(pb.x, pb.y);
    ctx.stroke();
    ctx.globalAlpha = alpha;
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.beginPath();
    ctx.moveTo(pa.x, pa.y);
    ctx.lineTo(pb.x, pb.y);
    ctx.stroke();
    ctx.restore();
  }

  function drawBoneLine3(ctx, a, b, fit, viewport, color, width = 3.5, alpha = 1) {
    const pa = project3(a, fit, viewport);
    const pb = project3(b, fit, viewport);
    ctx.save();
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';

    ctx.globalAlpha = 0.18 * alpha;
    ctx.strokeStyle = color;
    ctx.shadowColor = color;
    ctx.shadowBlur = 12;
    ctx.lineWidth = width + 7;
    ctx.beginPath();
    ctx.moveTo(pa.x, pa.y);
    ctx.lineTo(pb.x, pb.y);
    ctx.stroke();

    ctx.shadowBlur = 0;
    ctx.globalAlpha = 0.32 * alpha;
    ctx.strokeStyle = 'rgba(255,255,255,0.88)';
    ctx.lineWidth = width + 2.4;
    ctx.beginPath();
    ctx.moveTo(pa.x, pa.y);
    ctx.lineTo(pb.x, pb.y);
    ctx.stroke();

    ctx.globalAlpha = 0.92 * alpha;
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.beginPath();
    ctx.moveTo(pa.x, pa.y);
    ctx.lineTo(pb.x, pb.y);
    ctx.stroke();
    ctx.restore();
  }

  function drawSoftCapsule3(ctx, a, b, fit, viewport, style, width, alpha = 1) {
    const pa = project3(a, fit, viewport);
    const pb = project3(b, fit, viewport);

    ctx.save();
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    ctx.shadowColor = style.edge;
    ctx.shadowBlur = 9;

    ctx.globalAlpha = 0.68 * alpha;
    ctx.strokeStyle = style.fill;
    ctx.lineWidth = width;
    ctx.beginPath();
    ctx.moveTo(pa.x, pa.y);
    ctx.lineTo(pb.x, pb.y);
    ctx.stroke();

    ctx.shadowBlur = 0;
    ctx.globalAlpha = 0.44 * alpha;
    ctx.strokeStyle = style.core;
    ctx.lineWidth = Math.max(3, width * 0.48);
    ctx.beginPath();
    ctx.moveTo(pa.x, pa.y);
    ctx.lineTo(pb.x, pb.y);
    ctx.stroke();

    ctx.globalAlpha = 0.76 * alpha;
    ctx.strokeStyle = style.edge;
    ctx.lineWidth = Math.max(1.2, width * 0.12);
    ctx.beginPath();
    ctx.moveTo(pa.x, pa.y);
    ctx.lineTo(pb.x, pb.y);
    ctx.stroke();
    ctx.restore();
  }

  function drawSoftPad3(ctx, point, fit, viewport, style, radius, alpha = 1) {
    const projected = project3(point, fit, viewport);
    const size = Math.max(3, radius * projected.pointScale);

    ctx.save();
    ctx.globalAlpha = 0.58 * alpha;
    ctx.fillStyle = style.fill;
    ctx.shadowColor = style.edge;
    ctx.shadowBlur = 10;
    ctx.beginPath();
    ctx.arc(projected.x, projected.y, size, 0, Math.PI * 2);
    ctx.fill();

    ctx.shadowBlur = 0;
    ctx.globalAlpha = 0.72 * alpha;
    ctx.strokeStyle = style.edge;
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    ctx.arc(projected.x, projected.y, size, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();
  }

  function drawPoint3(ctx, point, fit, viewport, color, radius = 4, options = {}) {
    const projected = project3(point, fit, viewport);
    const size = Math.max(2, radius * projected.pointScale);
    ctx.save();
    if (options.glow !== false) {
      ctx.globalAlpha = 0.2;
      ctx.fillStyle = color;
      ctx.shadowColor = color;
      ctx.shadowBlur = 12;
      ctx.beginPath();
      ctx.arc(projected.x, projected.y, size * 2.45, 0, Math.PI * 2);
      ctx.fill();
      ctx.shadowBlur = 0;
      ctx.globalAlpha = 1;
    }
    ctx.fillStyle = color;
    ctx.strokeStyle = options.stroke || 'rgba(5,8,8,0.82)';
    ctx.lineWidth = options.lineWidth || 1.8;
    ctx.beginPath();
    ctx.arc(projected.x, projected.y, size, 0, Math.PI * 2);
    ctx.stroke();
    ctx.fill();
    ctx.fillStyle = 'rgba(255,255,255,0.5)';
    ctx.beginPath();
    ctx.arc(projected.x - size * 0.32, projected.y - size * 0.32, Math.max(1, size * 0.28), 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }

  function drawPillLabel(ctx, projected, label, color, options = {}) {
    const fontSize = options.fontSize || 10;
    const offsetX = options.offsetX ?? 7;
    const offsetY = options.offsetY ?? -7;
    const paddingX = options.paddingX || 5;
    const paddingY = options.paddingY || 3;

    ctx.save();
    ctx.font = `700 ${fontSize}px Microsoft YaHei UI, sans-serif`;
    const width = Math.ceil(ctx.measureText(label).width + paddingX * 2);
    const height = fontSize + paddingY * 2;
    const x = projected.x + offsetX;
    const y = projected.y + offsetY - height;
    const radius = Math.min(6, height / 2);

    ctx.fillStyle = 'rgba(3,6,6,0.82)';
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.1;
    ctx.beginPath();
    ctx.moveTo(x + radius, y);
    ctx.lineTo(x + width - radius, y);
    ctx.quadraticCurveTo(x + width, y, x + width, y + radius);
    ctx.lineTo(x + width, y + height - radius);
    ctx.quadraticCurveTo(x + width, y + height, x + width - radius, y + height);
    ctx.lineTo(x + radius, y + height);
    ctx.quadraticCurveTo(x, y + height, x, y + height - radius);
    ctx.lineTo(x, y + radius);
    ctx.quadraticCurveTo(x, y, x + radius, y);
    ctx.closePath();
    ctx.fill();
    ctx.stroke();

    ctx.fillStyle = options.textColor || color;
    ctx.fillText(label, x + paddingX, y + height - paddingY - 1);
    ctx.restore();
  }

  function averagePoint3(points) {
    const validPoints = points.filter(Boolean);
    if (validPoints.length === 0) {
      return null;
    }
    return {
      x: validPoints.reduce((sum, point) => sum + point.x, 0) / validPoints.length,
      y: validPoints.reduce((sum, point) => sum + point.y, 0) / validPoints.length,
      z: validPoints.reduce((sum, point) => sum + point.z, 0) / validPoints.length
    };
  }

  function interpolatedPoint3(a, b, ratio) {
    return {
      x: a.x + (b.x - a.x) * ratio,
      y: a.y + (b.y - a.y) * ratio,
      z: a.z + (b.z - a.z) * ratio
    };
  }

  function drawArrow3(ctx, from, to, fit, viewport, color, label = '') {
    if (!from || !to) {
      return;
    }
    const start = project3(from, fit, viewport);
    const end = project3(to, fit, viewport);
    const dx = end.x - start.x;
    const dy = end.y - start.y;
    const length = Math.hypot(dx, dy);
    if (length < 8) {
      return;
    }
    const ux = dx / length;
    const uy = dy / length;
    const arrowSize = 8;

    ctx.save();
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    ctx.lineWidth = 1.8;
    ctx.globalAlpha = 0.86;
    ctx.setLineDash([5, 5]);
    ctx.beginPath();
    ctx.moveTo(start.x, start.y);
    ctx.lineTo(end.x, end.y);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.beginPath();
    ctx.moveTo(end.x, end.y);
    ctx.lineTo(end.x - ux * arrowSize - uy * arrowSize * 0.55, end.y - uy * arrowSize + ux * arrowSize * 0.55);
    ctx.lineTo(end.x - ux * arrowSize + uy * arrowSize * 0.55, end.y - uy * arrowSize - ux * arrowSize * 0.55);
    ctx.closePath();
    ctx.fill();
    ctx.restore();

    if (label) {
      drawPillLabel(ctx, end, label, color, {
        fontSize: 9,
        offsetX: 8,
        offsetY: -7
      });
    }
  }

  function drawGrid3(ctx, fit, viewport) {
    const y = fit.center.y - fit.scale * 0.55;
    const range = fit.scale * 0.82;
    ctx.save();
    for (let i = -6; i <= 6; i++) {
      const isMajor = i === 0 || Math.abs(i) === 3 || Math.abs(i) === 6;
      const alpha = i === 0 ? 0.42 : (isMajor ? 0.18 : 0.08);
      const width = i === 0 ? 1.8 : (isMajor ? 1.1 : 0.8);
      const lineColor = `rgba(255,255,255,${alpha})`;
      drawLine3(ctx, { x: fit.center.x - range, y, z: fit.center.z + (range * i) / 6 }, { x: fit.center.x + range, y, z: fit.center.z + (range * i) / 6 }, fit, viewport, lineColor, width);
      drawLine3(ctx, { x: fit.center.x + (range * i) / 6, y, z: fit.center.z - range }, { x: fit.center.x + (range * i) / 6, y, z: fit.center.z + range }, fit, viewport, lineColor, width);
    }
    ctx.restore();
  }

  function drawAxes3(ctx, fit, viewport) {
    const origin = {
      x: fit.center.x - fit.scale * 0.45,
      y: fit.center.y - fit.scale * 0.45,
      z: fit.center.z - fit.scale * 0.45
    };
    const length = fit.scale * 0.22;
    const xEnd = { ...origin, x: origin.x + length };
    const yEnd = { ...origin, y: origin.y + length };
    const zEnd = { ...origin, z: origin.z + length };
    drawArrow3(ctx, origin, xEnd, fit, viewport, AXIS_COLORS.x, 'X');
    drawArrow3(ctx, origin, yEnd, fit, viewport, AXIS_COLORS.y, 'Y Up');
    drawArrow3(ctx, origin, zEnd, fit, viewport, AXIS_COLORS.z, 'Z');
  }

  function drawSceneBackground(ctx, rect, viewport) {
    ctx.save();
    const background = ctx.createLinearGradient(0, 0, 0, rect.height);
    background.addColorStop(0, '#020606');
    background.addColorStop(0.45, '#07100f');
    background.addColorStop(1, '#020303');
    ctx.fillStyle = background;
    ctx.fillRect(0, 0, rect.width, rect.height);

    ctx.strokeStyle = 'rgba(255,255,255,0.08)';
    ctx.lineWidth = 1;
    ctx.strokeRect(viewport.x, viewport.y, viewport.w, viewport.h);

    const shade = ctx.createLinearGradient(0, viewport.y, 0, viewport.y + viewport.h);
    shade.addColorStop(0, 'rgba(255,255,255,0.045)');
    shade.addColorStop(0.22, 'rgba(255,255,255,0)');
    shade.addColorStop(1, 'rgba(0,0,0,0.22)');
    ctx.fillStyle = shade;
    ctx.fillRect(viewport.x, viewport.y, viewport.w, viewport.h);
    ctx.restore();
  }

  function fingerBasePoint(handScene, finger) {
    const entry = handScene?.chains.find((chain) => chain.finger === finger);
    return entry?.chain?.[1] || null;
  }

  function fingerTipPoint(handScene, finger) {
    const entry = handScene?.chains.find((chain) => chain.finger === finger);
    return entry?.chain?.[entry.chain.length - 1] || null;
  }

  function averageProjectedDepth(points, fit, viewport) {
    const projected = points.map((point) => project3(point, fit, viewport));
    if (projected.length === 0) {
      return 0;
    }
    return projected.reduce((sum, point) => sum + point.depth, 0) / projected.length;
  }

  function drawPalmSurface3(ctx, handScene, fit, viewport) {
    const bases = FINGER_ORDER
      .map((finger) => fingerBasePoint(handScene, finger))
      .filter(Boolean);
    if (!handScene?.wrist || bases.length < 3) {
      return;
    }

    const color = HAND_COLORS[handScene.handSide] || '#ffffff';
    const projected = [handScene.wrist, ...bases].map((point) => project3(point, fit, viewport));

    ctx.save();
    ctx.beginPath();
    projected.forEach((point, index) => {
      if (index === 0) {
        ctx.moveTo(point.x, point.y);
      } else {
        ctx.lineTo(point.x, point.y);
      }
    });
    ctx.closePath();
    ctx.globalAlpha = 0.1;
    ctx.fillStyle = color;
    ctx.fill();
    ctx.globalAlpha = 0.26;
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.2;
    ctx.stroke();
    ctx.restore();

    for (let i = 0; i < bases.length - 1; i++) {
      drawBoneLine3(ctx, bases[i], bases[i + 1], fit, viewport, color, 1.4, 0.42);
    }
    drawBoneLine3(ctx, handScene.wrist, bases[0], fit, viewport, color, 1.3, 0.36);
    drawBoneLine3(ctx, handScene.wrist, bases[bases.length - 1], fit, viewport, color, 1.3, 0.36);
  }

  function drawHandSkin3(ctx, handScene, fit, viewport) {
    const style = HAND_SKIN_STYLES[handScene.handSide];
    if (!style) {
      return;
    }

    const bases = FINGER_ORDER
      .map((finger) => fingerBasePoint(handScene, finger))
      .filter(Boolean);
    if (bases.length >= 3) {
      const projected = [handScene.wrist, ...bases].map((point) => project3(point, fit, viewport));
      ctx.save();
      ctx.beginPath();
      projected.forEach((point, index) => {
        if (index === 0) {
          ctx.moveTo(point.x, point.y);
        } else {
          ctx.lineTo(point.x, point.y);
        }
      });
      ctx.closePath();
      ctx.globalAlpha = 0.52;
      ctx.fillStyle = style.fill;
      ctx.shadowColor = style.edge;
      ctx.shadowBlur = 14;
      ctx.fill();
      ctx.shadowBlur = 0;
      ctx.globalAlpha = 0.42;
      ctx.strokeStyle = style.edge;
      ctx.lineWidth = 2;
      ctx.stroke();
      ctx.restore();
    }

    for (const entry of handScene.chains) {
      for (let i = 1; i < entry.chain.length; i++) {
        const progress = i / Math.max(1, entry.chain.length - 1);
        const baseWidth = entry.finger === 'thumb' ? 15 : 13;
        const width = Math.max(5.2, baseWidth - progress * 6.4);
        drawSoftCapsule3(ctx, entry.chain[i - 1], entry.chain[i], fit, viewport, style, width, entry.finger === 'thumb' ? 0.92 : 0.82);
      }
      const tip = entry.chain[entry.chain.length - 1];
      if (tip) {
        drawSoftPad3(ctx, tip, fit, viewport, style, entry.finger === 'thumb' ? 6.4 : 5.4, 0.86);
      }
    }
  }

  function drawHandBackdrop3(ctx, handScene, fit, viewport) {
    if (!handScene?.points?.length) {
      return;
    }

    const projected = handScene.points.map((point) => project3(point, fit, viewport));
    const minX = Math.min(...projected.map((point) => point.x));
    const maxX = Math.max(...projected.map((point) => point.x));
    const minY = Math.min(...projected.map((point) => point.y));
    const maxY = Math.max(...projected.map((point) => point.y));
    const cx = (minX + maxX) / 2;
    const cy = (minY + maxY) / 2;
    const rx = Math.max(44, (maxX - minX) * 0.72);
    const ry = Math.max(38, (maxY - minY) * 0.72);
    const color = HAND_COLORS[handScene.handSide] || '#ffffff';

    ctx.save();
    const glow = ctx.createRadialGradient(cx, cy, 0, cx, cy, Math.max(rx, ry));
    glow.addColorStop(0, `${color}2e`);
    glow.addColorStop(0.7, `${color}12`);
    glow.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.fillStyle = glow;
    ctx.beginPath();
    ctx.ellipse(cx, cy, rx, ry, 0, 0, Math.PI * 2);
    ctx.fill();

    ctx.globalAlpha = 0.18;
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    ctx.ellipse(cx, cy, rx * 0.96, ry * 0.96, 0, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();
  }

  function drawHandOrientationCues3(ctx, handScene, fit, viewport) {
    const color = HAND_COLORS[handScene.handSide] || '#ffffff';
    const thumbTip = fingerTipPoint(handScene, 'thumb');
    const indexTip = fingerTipPoint(handScene, 'index');
    const middleTip = fingerTipPoint(handScene, 'middle');
    const pinkyTip = fingerTipPoint(handScene, 'pinky');
    const palmCenter = averagePoint3([
      handScene.wrist,
      fingerBasePoint(handScene, 'index'),
      fingerBasePoint(handScene, 'middle'),
      fingerBasePoint(handScene, 'ring'),
      fingerBasePoint(handScene, 'pinky')
    ]);

    if (thumbTip) {
      const projectedThumb = project3(thumbTip, fit, viewport);
      drawPillLabel(ctx, projectedThumb, FINGER_LABELS.thumb, FINGER_COLORS.thumb, {
        fontSize: 10,
        offsetX: 9,
        offsetY: -8,
        textColor: '#fff0bd'
      });
      drawBoneLine3(ctx, handScene.wrist, thumbTip, fit, viewport, FINGER_COLORS.thumb, 1.2, 0.32);
    }

    for (const finger of FINGER_ORDER) {
      if (finger === 'thumb') {
        continue;
      }
      const tip = fingerTipPoint(handScene, finger);
      if (!tip) {
        continue;
      }
      const projectedTip = project3(tip, fit, viewport);
      drawPillLabel(ctx, projectedTip, FINGER_LABELS[finger], FINGER_COLORS[finger] || color, {
        fontSize: 9,
        offsetX: 5,
        offsetY: -5
      });
    }

    if (indexTip && pinkyTip) {
      drawBoneLine3(ctx, pinkyTip, indexTip, fit, viewport, color, 1.1, 0.22);
    }

    if (palmCenter) {
      drawPoint3(ctx, palmCenter, fit, viewport, color, 3.3, {
        stroke: 'rgba(255,255,255,0.55)',
        lineWidth: 1.4
      });
      const projectedPalm = project3(palmCenter, fit, viewport);
      drawPillLabel(ctx, projectedPalm, 'Palm', color, {
        fontSize: 9,
        offsetX: -18,
        offsetY: 23
      });
    }

    if (middleTip) {
      const arrowStart = palmCenter || handScene.wrist;
      const arrowEnd = interpolatedPoint3(arrowStart, middleTip, 0.42);
      drawArrow3(ctx, arrowStart, arrowEnd, fit, viewport, color, 'Fingers');
    }

    const projectedWrist = project3(handScene.wrist, fit, viewport);
    drawPillLabel(ctx, projectedWrist, handScene.handSide === 'left' ? 'LEFT' : 'RIGHT', color, {
      fontSize: 11,
      offsetX: 10,
      offsetY: -12
    });
  }

  function drawHandScene3(ctx, handScene, fit, viewport, label) {
    if (!handScene || handScene.chains.length === 0) {
      return;
    }

    drawHandBackdrop3(ctx, handScene, fit, viewport);
    drawHandSkin3(ctx, handScene, fit, viewport);
    drawPalmSurface3(ctx, handScene, fit, viewport);

    const chainsByDepth = [...handScene.chains].sort((a, b) => (
      averageProjectedDepth(b.chain, fit, viewport) - averageProjectedDepth(a.chain, fit, viewport)
    ));

    for (const entry of chainsByDepth) {
      for (let i = 1; i < entry.chain.length; i++) {
        const segmentProgress = i / Math.max(1, entry.chain.length - 1);
        const baseWidth = entry.finger === 'thumb' ? 4.3 : 3.9;
        const width = baseWidth - segmentProgress * 1.35;
        drawBoneLine3(ctx, entry.chain[i - 1], entry.chain[i], fit, viewport, entry.color, Math.max(2.25, width));
      }
    }

    for (const entry of chainsByDepth) {
      for (let i = 0; i < entry.chain.length; i++) {
        const pointProgress = i / Math.max(1, entry.chain.length - 1);
        const baseRadius = entry.finger === 'thumb' ? 3.65 : 3.15;
        const radius = baseRadius - pointProgress * 1.25;
        drawPoint3(ctx, entry.chain[i], fit, viewport, entry.color, Math.max(1.85, radius));
      }
    }
    drawPoint3(ctx, handScene.wrist, fit, viewport, HAND_COLORS[handScene.handSide], 4.5);
    drawHandOrientationCues3(ctx, handScene, fit, viewport);
  }

  function buildViveMarkers(viveRecords, leftScene, rightScene) {
    return {
      left_wrist: {
        role: 'left_wrist',
        label: 'Vive L',
        color: HAND_COLORS.left,
        point: trackerPoint(viveRecords.left_wrist),
        anchor: leftScene?.wrist || null
      },
      right_wrist: {
        role: 'right_wrist',
        label: 'Vive R',
        color: HAND_COLORS.right,
        point: trackerPoint(viveRecords.right_wrist),
        anchor: rightScene?.wrist || null
      },
      head: {
        role: 'head',
        label: 'Vive Head',
        color: HEAD_TRACKER_COLOR,
        point: trackerPoint(viveRecords.head),
        anchor: null
      }
    };
  }

  function drawViveMarker3(ctx, marker, fit, viewport) {
    if (!marker?.point) {
      return;
    }

    if (marker.anchor && pointDistance(marker.anchor, marker.point) > 0.003) {
      drawBoneLine3(ctx, marker.anchor, marker.point, fit, viewport, 'rgba(255,255,255,0.55)', 1.3, 0.5);
    }

    const projected = project3(marker.point, fit, viewport);
    const size = Math.max(4, 5.2 * projected.pointScale);
    ctx.save();
    ctx.globalAlpha = 0.18;
    ctx.fillStyle = marker.color;
    ctx.shadowColor = marker.color;
    ctx.shadowBlur = 12;
    ctx.beginPath();
    ctx.arc(projected.x, projected.y, size * 2.3, 0, Math.PI * 2);
    ctx.fill();
    ctx.shadowBlur = 0;
    ctx.globalAlpha = 1;
    ctx.strokeStyle = marker.color;
    ctx.lineWidth = 2.4;
    ctx.beginPath();
    ctx.arc(projected.x, projected.y, size, 0, Math.PI * 2);
    ctx.stroke();
    ctx.fillStyle = 'rgba(5,8,8,0.88)';
    ctx.beginPath();
    ctx.arc(projected.x, projected.y, Math.max(2.4, size * 0.38), 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = 'rgba(236,244,241,0.72)';
    ctx.font = '11px Microsoft YaHei UI, sans-serif';
    ctx.fillText(marker.label, projected.x + size + 5, projected.y + 4);
    ctx.restore();
  }

  function drawViveStatus(ctx, rect, viveRecords) {
    const roles = [
      { key: 'left_wrist', label: 'L', color: HAND_COLORS.left },
      { key: 'head', label: 'H', color: HEAD_TRACKER_COLOR },
      { key: 'right_wrist', label: 'R', color: HAND_COLORS.right }
    ];
    const startX = rect.width - 114;
    const y = 22;

    ctx.save();
    ctx.font = '11px Microsoft YaHei UI, sans-serif';
    ctx.fillStyle = 'rgba(235,244,241,0.66)';
    ctx.fillText('Vive', startX - 36, y + 4);
    roles.forEach((role, index) => {
      const x = startX + index * 34;
      const active = Boolean(viveRecords[role.key]);
      ctx.beginPath();
      ctx.fillStyle = active ? role.color : 'rgba(255,255,255,0.18)';
      ctx.arc(x, y, 4.8, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = active ? 'rgba(235,244,241,0.78)' : 'rgba(235,244,241,0.34)';
      ctx.fillText(role.label, x + 7, y + 4);
    });
    ctx.restore();
  }

  function drawEmptyHandScene(ctx, rect) {
    ctx.save();
    ctx.fillStyle = 'rgba(255,255,255,0.54)';
    ctx.font = '13px Microsoft YaHei UI, sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText('\u6682\u65e0 Manus / tracker \u4e09\u7ef4\u6570\u636e', rect.width / 2, rect.height / 2);
    ctx.restore();
  }

  function renderHandData(t) {
    const canvas = els.handDataCanvas;
    const leftManus = nearestRecord(state.series.manusByHand.left || [], t, 0.35);
    const rightManus = nearestRecord(state.series.manusByHand.right || [], t, 0.35);
    const leftScene = leftManus ? buildHandChains(leftManus, 'left') : null;
    const rightScene = rightManus ? buildHandChains(rightManus, 'right') : null;
    const viveRecords = {
      left_wrist: nearestTrackerRecord('left_wrist', t),
      right_wrist: nearestTrackerRecord('right_wrist', t),
      head: nearestTrackerRecord('head', t)
    };
    const viveMarkers = buildViveMarkers(viveRecords, leftScene, rightScene);
    const trackerEntries = Object.values(viveMarkers).filter((entry) => entry?.point);
    const scenePoints = collectScenePoints(leftScene, rightScene, trackerEntries);

    if (renderThreeHandData(leftScene, rightScene, viveMarkers, scenePoints)) {
      return { leftManus, rightManus };
    }

    const ctx = canvas.getContext('2d');
    const rect = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const width = Math.max(1, Math.round(rect.width * dpr));
    const height = Math.max(1, Math.round(rect.height * dpr));
    if (canvas.width !== width || canvas.height !== height) {
      canvas.width = width;
      canvas.height = height;
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, rect.width, rect.height);

    const viewport = { x: 18, y: 18, w: rect.width - 36, h: rect.height - 36 };

    drawSceneBackground(ctx, rect, viewport);

    if (scenePoints.length === 0) {
      drawEmptyHandScene(ctx, rect);
      drawViveStatus(ctx, rect, viveRecords);
      return { leftManus, rightManus };
    }

    const fit = computeSceneFit(scenePoints);
    drawGrid3(ctx, fit, viewport);
    drawAxes3(ctx, fit, viewport);
    drawHandScene3(ctx, leftScene, fit, viewport, 'Left');
    drawHandScene3(ctx, rightScene, fit, viewport, 'Right');
    drawViveMarker3(ctx, viveMarkers.left_wrist, fit, viewport);
    drawViveMarker3(ctx, viveMarkers.right_wrist, fit, viewport);
    drawViveMarker3(ctx, viveMarkers.head, fit, viewport);

    drawViveStatus(ctx, rect, viveRecords);

    ctx.save();
    ctx.fillStyle = 'rgba(235,244,241,0.66)';
    ctx.font = '12px Microsoft YaHei UI, sans-serif';
    ctx.fillText('\u62d6\u62fd\u65cb\u8f6c / \u6eda\u8f6e\u7f29\u653e', viewport.x + 10, viewport.y + viewport.h - 12);
    ctx.restore();

    return { leftManus, rightManus };
  }

  function renderReadout(t, tactile, hands) {
    const leftStats = pressureStats(tactile.left);
    const rightStats = pressureStats(tactile.right);
    const viveRoles = Object.entries(state.series.viveByRole)
      .map(([role, records]) => ({ role, record: nearestRecord(records, t, 0.35) }))
      .filter((entry) => entry.record)
      .map((entry) => entry.role);
    const lines = [
      `Session: ${state.data?.manifest?.sessionId || '--'}`,
      `Time: ${formatTime(t)} / ${formatTime(state.durationSec)}`,
      `Tactile L: seq=${tactile.left?.sourceSequence ?? '--'} max=${leftStats.max.toFixed(1)} mean=${leftStats.mean.toFixed(1)} active=${leftStats.active}`,
      `Tactile R: seq=${tactile.right?.sourceSequence ?? '--'} max=${rightStats.max.toFixed(1)} mean=${rightStats.mean.toFixed(1)} active=${rightStats.active}`,
      `Manus L bones: ${hands.leftManus?.bones?.length ?? 0}`,
      `Manus R bones: ${hands.rightManus?.bones?.length ?? 0}`,
      `Tracker roles: ${viveRoles.length ? viveRoles.join(', ') : '--'}`
    ];
    els.dataReadout.textContent = lines.join('\n');
  }

  function bind3dCanvasControls() {
    const canvas = els.handDataCanvas;

    canvas.addEventListener('pointerdown', (event) => {
      state.view3d.isDragging = true;
      state.view3d.lastX = event.clientX;
      state.view3d.lastY = event.clientY;
      canvas.classList.add('is-dragging');
      canvas.setPointerCapture(event.pointerId);
    });

    canvas.addEventListener('pointermove', (event) => {
      if (!state.view3d.isDragging) {
        return;
      }

      const dx = event.clientX - state.view3d.lastX;
      const dy = event.clientY - state.view3d.lastY;
      state.view3d.lastX = event.clientX;
      state.view3d.lastY = event.clientY;
      state.view3d.yaw += dx * 0.008;
      state.view3d.pitch = Math.max(-1.25, Math.min(1.25, state.view3d.pitch + dy * 0.006));
      renderAt(state.currentT, { hardSyncMedia: false });
    });

    function stopDragging(event) {
      state.view3d.isDragging = false;
      canvas.classList.remove('is-dragging');
      if (event && canvas.hasPointerCapture(event.pointerId)) {
        canvas.releasePointerCapture(event.pointerId);
      }
    }

    canvas.addEventListener('pointerup', stopDragging);
    canvas.addEventListener('pointercancel', stopDragging);
    canvas.addEventListener('wheel', (event) => {
      event.preventDefault();
      const nextDistance = state.view3d.distance * (event.deltaY > 0 ? 1.08 : 0.92);
      state.view3d.distance = Math.max(1.55, Math.min(6.2, nextDistance));
      renderAt(state.currentT, { hardSyncMedia: false });
    }, { passive: false });
  }

  function formatTrackerPosition(record) {
    const point = trackerPoint(record);
    if (!point) {
      return '';
    }

    return `${point.x.toFixed(2)}, ${point.y.toFixed(2)}, ${point.z.toFixed(2)}`;
  }

  function renderVideoStatuses(t) {
    for (const role of VIDEO_ROLES) {
      const entry = state.series?.dji?.[role];
      const frame = nearestRecord(entry?.timeline || [], t, 0.2);
      const trackerRole = CAMERA_VIVE_ROLES[role];
      const tracker = nearestTrackerRecord(trackerRole, t);
      const trackerPosition = formatTrackerPosition(tracker);
      const videoText = frame
        ? `${VIDEO_LABELS[role]} | frame ${frame.frameIndex ?? '--'} | ${formatTime(frame.t)}`
        : `${VIDEO_LABELS[role]} | --`;
      els.statuses[role].textContent = trackerPosition
        ? `${videoText} | Vive ${trackerRole}: ${trackerPosition}`
        : videoText;
    }
  }

  function renderAt(t, { hardSyncMedia = false } = {}) {
    state.currentT = Math.max(0, Math.min(state.durationSec || 0, t));
    const rangeMax = Number.parseInt(els.timeRange.max, 10) || 1000;
    els.timeRange.value = String(Math.round((state.currentT / Math.max(0.001, state.durationSec)) * rangeMax));
    els.timeReadout.textContent = `${formatTime(state.currentT)} / ${formatTime(state.durationSec)}`;

    if (!state.data || !state.series) {
      return;
    }

    const tactile = renderTactile(state.currentT);
    const hands = renderHandData(state.currentT);
    renderReadout(state.currentT, tactile, hands);
    renderVideoStatuses(state.currentT);
    syncMedia(state.currentT, hardSyncMedia);
  }

  async function loadSessions() {
    const payload = await fetchJson('/api/replay/sessions');
    state.sessions = payload.sessions || [];
    els.sessionSelect.innerHTML = '';

    if (state.sessions.length === 0) {
      const option = document.createElement('option');
      option.textContent = '\u6ca1\u6709\u627e\u5230 data_raw \u5f55\u5236';
      option.value = '';
      els.sessionSelect.appendChild(option);
      setStatus('\u6ca1\u6709\u627e\u5230 data_raw \u5f55\u5236\u3002\u5148\u5b8c\u6210\u4e00\u6b21\u91c7\u96c6\uff0c\u6216\u8fd0\u884c\u79bb\u7ebf\u5bf9\u9f50\u540e\u518d\u6253\u5f00\u56de\u653e\u9875\u3002');
      return null;
    }

    for (const session of state.sessions) {
      const option = document.createElement('option');
      option.value = session.sessionId;
      option.textContent = session.startedAtIso
        ? `${session.sessionId} (${session.startedAtIso})`
        : session.sessionId;
      els.sessionSelect.appendChild(option);
    }

    return state.sessions.some((session) => session.sessionId === DEFAULT_SESSION_ID)
      ? DEFAULT_SESSION_ID
      : state.sessions[0].sessionId;
  }

  async function loadSession(sessionId) {
    if (!sessionId) {
      return;
    }

    setPlaying(false);
    setStatus(`\u6b63\u5728\u52a0\u8f7d ${sessionId} ...`);
    const payload = await fetchJson(`/api/replay/session/${encodeURIComponent(sessionId)}/data`);
    state.data = payload;
    state.series = prepareSeries(payload);
    state.durationSec = Math.max(0.001, Number(payload.durationSec) || 0);
    state.currentT = 0;
    els.timeRange.max = '10000';
    els.timeRange.value = '0';

    for (const role of VIDEO_ROLES) {
      setVideo(role, payload.streams.dji?.[role]);
    }

    state.handRenderers.left.clear();
    state.handRenderers.right.clear();
    renderAt(0, { hardSyncMedia: true });
  }

  function rerenderAfterPanelResize() {
    requestAnimationFrame(() => {
      renderAt(state.currentT, { hardSyncMedia: false });
      requestAnimationFrame(() => renderAt(state.currentT, { hardSyncMedia: false }));
    });
  }

  function closeExpandedPanel() {
    if (!state.expandedPanel) {
      return;
    }
    state.expandedPanel.classList.remove('is-expanded');
    state.expandedPanel.setAttribute('aria-expanded', 'false');
    document.body.classList.remove('has-expanded-panel');
    state.expandedPanel = null;
    rerenderAfterPanelResize();
  }

  function expandPanel(panel) {
    if (!panel || state.expandedPanel === panel) {
      return;
    }
    closeExpandedPanel();
    panel.classList.add('is-expanded');
    panel.setAttribute('aria-expanded', 'true');
    document.body.classList.add('has-expanded-panel');
    state.expandedPanel = panel;
    rerenderAfterPanelResize();
  }

  function ensurePanelCloseButton(panel) {
    if (panel.querySelector('.panel-expand-close')) {
      return;
    }
    const button = document.createElement('button');
    button.className = 'panel-expand-close';
    button.type = 'button';
    button.textContent = 'x';
    button.title = '\u5173\u95ed\u653e\u5927';
    button.setAttribute('aria-label', '\u5173\u95ed\u653e\u5927');
    button.addEventListener('click', (event) => {
      event.stopPropagation();
      closeExpandedPanel();
    });
    panel.appendChild(button);
  }

  function bindPanelExpansion() {
    const panels = Array.from(document.querySelectorAll('.panel-head, .panel-tactile, .panel-data, .panel-wrist > .sub-panel'));
    panels.forEach((panel) => {
      panel.classList.add('expandable-panel');
      panel.setAttribute('tabindex', '0');
      panel.setAttribute('role', 'button');
      panel.setAttribute('aria-expanded', 'false');
      panel.title = '\u70b9\u51fb\u653e\u5927';
      ensurePanelCloseButton(panel);

      panel.addEventListener('click', (event) => {
        if (event.target.closest('.panel-expand-close')) {
          return;
        }
        if (state.expandedPanel !== panel) {
          expandPanel(panel);
        }
      });

      panel.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          expandPanel(panel);
        }
      });
    });

    els.panelBackdrop?.addEventListener('click', closeExpandedPanel);
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        closeExpandedPanel();
      }
    });
  }

  function bindEvents() {
    els.refreshButton.addEventListener('click', async () => {
      try {
        const selected = await loadSessions();
        await loadSession(els.sessionSelect.value || selected);
      } catch (error) {
        setStatus(error.message);
      }
    });

    els.sessionSelect.addEventListener('change', () => {
      loadSession(els.sessionSelect.value).catch((error) => setStatus(error.message));
    });

    els.playButton.addEventListener('click', () => {
      if (!state.data) {
        return;
      }
      setPlaying(!state.isPlaying);
    });

    els.speedSelect.addEventListener('change', () => {
      state.speed = Number.parseFloat(els.speedSelect.value) || 1;
      updateMediaPlaybackRates();
    });

    els.timeRange.addEventListener('input', () => {
      const value = Number.parseInt(els.timeRange.value, 10) || 0;
      const max = Number.parseInt(els.timeRange.max, 10) || 10000;
      renderAt((value / max) * state.durationSec, { hardSyncMedia: true });
    });

    window.addEventListener('resize', () => {
      renderAt(state.currentT, { hardSyncMedia: false });
    });
  }

  async function init() {
    cacheElements();
    state.handRenderers = window.TactileHeatmap.createHandRenderers({
      leftCanvasId: 'replayCanvasLeft',
      rightCanvasId: 'replayCanvasRight'
    });
    window.TactileHeatmap.setupCanvasInteraction({
      canvasId: 'replayCanvasLeft',
      hand: 'left',
      handRenderers: state.handRenderers,
      tooltipId: 'tooltip'
    });
    window.TactileHeatmap.setupCanvasInteraction({
      canvasId: 'replayCanvasRight',
      hand: 'right',
      handRenderers: state.handRenderers,
      tooltipId: 'tooltip'
    });
    state.threeHandRenderer = initThreeHandRenderer();
    bind3dCanvasControls();
    bindPanelExpansion();
    bindEvents();

    try {
      const firstSessionId = await loadSessions();
      if (firstSessionId) {
        els.sessionSelect.value = firstSessionId;
        await loadSession(firstSessionId);
      }
    } catch (error) {
      setStatus(error.message);
    }
  }

  document.addEventListener('DOMContentLoaded', init);
})();
