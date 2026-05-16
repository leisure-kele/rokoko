// 触觉热力图前端组件：接收 WebSocket 推送的压力帧，
// 渲染到 SVG 手部示意图并在区域上叠加分级着色。
(function attachTactileHeatmap(global) {
  const HAND_REGION_ORDER = [
    'palm',
    'thumb_tip',
    'index_tip',
    'middle_tip',
    'ring_tip',
    'little_tip'
  ];

  const HAND_REGION_LABELS = {
    palm: '掌心',
    thumb_tip: '拇指指腹',
    index_tip: '食指指腹',
    middle_tip: '中指指腹',
    ring_tip: '无名指指腹',
    little_tip: '小指指腹'
  };

  const LEFT_HAND_REGION_LAYOUT = {
    palm: { center: [0.50, 0.72], rx: 0.25, ry: 0.20, angleDeg: 0.0, sigma: 0.080 },
    thumb_tip: { center: [0.84, 0.50], rx: 0.065, ry: 0.080, angleDeg: 18.0, sigma: 0.050 },
    index_tip: { center: [0.64, 0.22], rx: 0.055, ry: 0.075, angleDeg: 0.0, sigma: 0.045 },
    middle_tip: { center: [0.52, 0.16], rx: 0.055, ry: 0.080, angleDeg: 0.0, sigma: 0.045 },
    ring_tip: { center: [0.39, 0.20], rx: 0.055, ry: 0.075, angleDeg: 0.0, sigma: 0.045 },
    little_tip: { center: [0.24, 0.31], rx: 0.052, ry: 0.070, angleDeg: 0.0, sigma: 0.045 }
  };

  const RIGHT_HAND_REGION_LAYOUT = {
    palm: { center: [0.50, 0.72], rx: 0.25, ry: 0.20, angleDeg: 0.0, sigma: 0.080 },
    thumb_tip: { center: [0.16, 0.50], rx: 0.065, ry: 0.080, angleDeg: -18.0, sigma: 0.050 },
    index_tip: { center: [0.36, 0.22], rx: 0.055, ry: 0.075, angleDeg: 0.0, sigma: 0.045 },
    middle_tip: { center: [0.48, 0.16], rx: 0.055, ry: 0.080, angleDeg: 0.0, sigma: 0.045 },
    ring_tip: { center: [0.61, 0.20], rx: 0.055, ry: 0.075, angleDeg: 0.0, sigma: 0.045 },
    little_tip: { center: [0.76, 0.31], rx: 0.052, ry: 0.070, angleDeg: 0.0, sigma: 0.045 }
  };

  const LEFT_HAND_REGION_SENSOR_MATRIX_IDS = {
    palm: [
      [207, 206, 205, 204, 203, 202, 201, 200, 199, 198, 197, 196, 0, 0, 0],
      [191, 190, 189, 188, 187, 186, 185, 184, 183, 182, 181, 180, 179, 178, 177],
      [175, 174, 173, 172, 171, 170, 169, 168, 167, 166, 165, 164, 163, 162, 161],
      [159, 158, 157, 156, 155, 154, 153, 152, 151, 150, 149, 148, 147, 146, 145],
      [143, 142, 141, 140, 139, 138, 137, 136, 135, 134, 133, 132, 131, 130, 129]
    ],
    thumb_tip: [[19, 18, 17], [3, 2, 1], [243, 242, 241], [227, 226, 225]],
    index_tip: [[22, 21, 20], [6, 5, 4], [246, 245, 244], [230, 229, 228]],
    middle_tip: [[25, 24, 23], [9, 8, 7], [249, 248, 247], [233, 232, 231]],
    ring_tip: [[28, 27, 26], [12, 11, 10], [252, 251, 250], [236, 235, 234]],
    little_tip: [[31, 30, 29], [15, 14, 13], [255, 254, 253], [239, 238, 237]]
  };

  const RIGHT_HAND_REGION_SENSOR_MATRIX_IDS = {
    palm: [
      [0, 0, 0, 61, 60, 59, 58, 57, 56, 55, 54, 53, 52, 51, 50],
      [80, 79, 78, 77, 76, 75, 74, 73, 72, 71, 70, 69, 68, 67, 66],
      [96, 95, 94, 93, 92, 91, 90, 89, 88, 87, 86, 85, 84, 83, 82],
      [112, 111, 110, 109, 108, 107, 106, 105, 104, 103, 102, 101, 100, 99, 98],
      [128, 127, 126, 125, 124, 123, 122, 121, 120, 119, 118, 117, 116, 115, 114]
    ],
    thumb_tip: [[240, 239, 238], [256, 255, 254], [16, 15, 14], [32, 31, 30]],
    index_tip: [[237, 236, 235], [253, 252, 251], [13, 12, 11], [29, 28, 27]],
    middle_tip: [[234, 233, 232], [250, 249, 248], [10, 9, 8], [26, 25, 24]],
    ring_tip: [[231, 230, 229], [247, 246, 245], [7, 6, 5], [23, 22, 21]],
    little_tip: [[228, 227, 226], [244, 243, 242], [4, 3, 2], [20, 19, 18]]
  };

  const HEAT_STOPS = [
    [0.00, [0, 0, 139]],
    [0.20, [0, 255, 255]],
    [0.40, [0, 200, 0]],
    [0.65, [255, 255, 0]],
    [0.82, [255, 165, 0]],
    [1.00, [139, 0, 0]]
  ];

  const HEATMAP_LINEAR_MAX_VALUE = 100;
  const GRID_HEIGHT = 240;
  const GRID_WIDTH = 200;
  const FIGURE_BACKGROUND = '#111111';
  const FIGURE_MARGIN_SCALE = 0.96;
  const FINGER_OUTLINE_SHIFT = 0.024;
  const HEATMAP_POINT_SIGMA_SCALE = 0.5;

  function clamp(value, minValue, maxValue) {
    return Math.min(maxValue, Math.max(minValue, value));
  }

  function lerp(a, b, t) {
    return a + (b - a) * t;
  }

  function buildHeatColorLut(size = 256) {
    const lut = new Uint8ClampedArray(size * 3);

    for (let i = 0; i < size; i++) {
      const t = i / (size - 1);
      let leftStop = HEAT_STOPS[0];
      let rightStop = HEAT_STOPS[HEAT_STOPS.length - 1];

      for (let s = 0; s < HEAT_STOPS.length - 1; s++) {
        const current = HEAT_STOPS[s];
        const next = HEAT_STOPS[s + 1];
        if (t >= current[0] && t <= next[0]) {
          leftStop = current;
          rightStop = next;
          break;
        }
      }

      const span = Math.max(1e-6, rightStop[0] - leftStop[0]);
      const localT = clamp((t - leftStop[0]) / span, 0, 1);
      const base = i * 3;

      lut[base] = Math.round(lerp(leftStop[1][0], rightStop[1][0], localT));
      lut[base + 1] = Math.round(lerp(leftStop[1][1], rightStop[1][1], localT));
      lut[base + 2] = Math.round(lerp(leftStop[1][2], rightStop[1][2], localT));
    }

    return lut;
  }

  const HEAT_COLOR_LUT = buildHeatColorLut();

  class GloveHeatmapRenderer {
    constructor(canvas, handSide = 'left') {
      this.canvas = canvas;
      this.ctx = canvas.getContext('2d');
      this.handSide = handSide;
      this.gridWidth = GRID_WIDTH;
      this.gridHeight = GRID_HEIGHT;
      this.gridSize = this.gridWidth * this.gridHeight;
      this.gridXs = new Float32Array(this.gridWidth);
      this.gridYs = new Float32Array(this.gridHeight);
      this.sensorBasisEntries = [];
      this.regionSensorPoints = {};
      this.connectorPolygons = {};
      this.totalBasisSum = new Float32Array(this.gridSize);
      this.fieldSum = new Float32Array(this.gridSize);
      this.rawField = new Float32Array(this.gridSize);
      this.displayMask = new Uint8Array(this.gridSize);
      this.lastValues = [];
      this.heatCanvas = document.createElement('canvas');
      this.heatCanvas.width = this.gridWidth;
      this.heatCanvas.height = this.gridHeight;
      this.heatCtx = this.heatCanvas.getContext('2d');
      this.imageData = this.heatCtx.createImageData(this.gridWidth, this.gridHeight);

      for (let x = 0; x < this.gridWidth; x++) {
        this.gridXs[x] = x / (this.gridWidth - 1);
      }

      for (let y = 0; y < this.gridHeight; y++) {
        this.gridYs[y] = y / (this.gridHeight - 1);
      }

      this.regionLayout = handSide === 'left' ? LEFT_HAND_REGION_LAYOUT : RIGHT_HAND_REGION_LAYOUT;
      this.regionSensorMatrixIds = handSide === 'left'
        ? LEFT_HAND_REGION_SENSOR_MATRIX_IDS
        : RIGHT_HAND_REGION_SENSOR_MATRIX_IDS;
      this.outlineRegionLayout = this.buildOutlineRegionLayout();
      this.regionSensorMatrices = this.normalizeRegionSensorMatrices(this.regionSensorMatrixIds);

      this.buildRegionInterpolators();
      this.zeroFillMask = this.buildFingerZeroFillMask(this.outlineRegionLayout);
      this.clear();
    }

    clear() {
      this.rawField.fill(Number.NaN);
      this.displayMask.fill(0);
      this.imageData.data.fill(0);
      this.heatCtx.clearRect(0, 0, this.gridWidth, this.gridHeight);
      this.heatCtx.putImageData(this.imageData, 0, 0);
      this.draw();
    }

    normalizeRegionSensorMatrices(regionSensorMatrixIds) {
      const normalized = {};

      for (const region of HAND_REGION_ORDER) {
        const sensorMatrix = this.normalizeSensorMatrix(regionSensorMatrixIds[region]);
        if (sensorMatrix) {
          normalized[region] = sensorMatrix;
        }
      }

      return normalized;
    }

    normalizeSensorMatrix(sensorMatrix) {
      if (!Array.isArray(sensorMatrix) || sensorMatrix.length === 0) {
        return null;
      }

      const expectedWidth = Array.isArray(sensorMatrix[0]) ? sensorMatrix[0].length : 0;
      if (expectedWidth <= 0) {
        return null;
      }

      const normalizedRows = [];

      for (const row of sensorMatrix) {
        if (!Array.isArray(row) || row.length !== expectedWidth) {
          return null;
        }

        normalizedRows.push(row.map((sensorId) => {
          const id = Number.parseInt(sensorId, 10);
          if (!Number.isFinite(id) || id < 1 || id > 256) {
            return 0;
          }
          return id;
        }));
      }

      return normalizedRows;
    }

    buildRegionInterpolators() {
      for (const region of HAND_REGION_ORDER) {
        const spec = this.outlineRegionLayout[region];
        const sensorMatrix = this.regionSensorMatrices[region];

        if (!spec || !sensorMatrix) {
          continue;
        }

        const { sensorIndices, centers } = this.matrixPointsFromSensorMatrix(sensorMatrix, spec);
        if (sensorIndices.length === 0) {
          continue;
        }

        this.regionSensorPoints[region] = sensorIndices.map((sensorIndex, index) => ({
          sensorIndex,
          x: centers[index][0],
          y: centers[index][1]
        }));

        const regionMask = this.buildEllipseRegionMask(spec);
        const sigma = Math.max(1e-4, Number(spec.sigma || 0.05) * HEATMAP_POINT_SIGMA_SCALE);
        const { basisList, basisSum } = this.buildSensorPointBasis(centers, regionMask, sigma);

        for (let i = 0; i < sensorIndices.length; i++) {
          this.sensorBasisEntries.push({
            sensorIndex: sensorIndices[i],
            basis: basisList[i]
          });
        }

        for (let i = 0; i < this.gridSize; i++) {
          this.totalBasisSum[i] += basisSum[i];
        }
      }
    }

    matrixPointsFromSensorMatrix(sensorMatrix, spec) {
      const sensorIndices = [];
      const centers = [];
      const rows = sensorMatrix.length;
      const cols = sensorMatrix[0].length;
      const angle = (Number(spec.angleDeg || 0) * Math.PI) / 180;
      const cosAngle = Math.cos(angle);
      const sinAngle = Math.sin(angle);

      for (let row = 0; row < rows; row++) {
        for (let col = 0; col < cols; col++) {
          const sensorId = sensorMatrix[row][col];
          if (sensorId <= 0) {
            continue;
          }

          const u = (col + 0.5) / cols;
          const v = (row + 0.5) / rows;
          const xNorm = (u - 0.5) * 2;
          const yNorm = (v - 0.5) * 2;
          const ex = xNorm * Number(spec.rx);
          const ey = yNorm * Number(spec.ry);
          const x = spec.center[0] + cosAngle * ex - sinAngle * ey;
          const y = spec.center[1] + sinAngle * ex + cosAngle * ey;

          sensorIndices.push(sensorId - 1);
          centers.push([x, y]);
        }
      }

      return { sensorIndices, centers };
    }

    buildEllipseRegionMask(spec) {
      const mask = new Uint8Array(this.gridSize);
      const cx = Number(spec.center[0]);
      const cy = Number(spec.center[1]);
      const rx = Math.max(1e-6, Number(spec.rx));
      const ry = Math.max(1e-6, Number(spec.ry));
      const angle = (Number(spec.angleDeg || 0) * Math.PI) / 180;
      const cosAngle = Math.cos(angle);
      const sinAngle = Math.sin(angle);

      let idx = 0;
      for (let row = 0; row < this.gridHeight; row++) {
        const gy = this.gridYs[row];
        for (let col = 0; col < this.gridWidth; col++, idx++) {
          const dx = this.gridXs[col] - cx;
          const dy = gy - cy;
          const xr = dx * cosAngle + dy * sinAngle;
          const yr = -dx * sinAngle + dy * cosAngle;
          const xNorm = xr / rx;
          const yNorm = yr / ry;
          if (xNorm * xNorm + yNorm * yNorm <= 1) {
            mask[idx] = 1;
          }
        }
      }

      return mask;
    }

    buildSensorPointBasis(centers, regionMask, sigma) {
      const basisList = [];
      const basisSum = new Float32Array(this.gridSize);
      const invTwoSigmaSq = 1 / (2 * sigma * sigma);

      for (const center of centers) {
        const basis = new Float32Array(this.gridSize);
        let idx = 0;
        for (let row = 0; row < this.gridHeight; row++) {
          const gy = this.gridYs[row];
          for (let col = 0; col < this.gridWidth; col++, idx++) {
            if (!regionMask[idx]) {
              continue;
            }

            const dx = this.gridXs[col] - center[0];
            const dy = gy - center[1];
            const value = Math.exp(-(dx * dx + dy * dy) * invTwoSigmaSq);
            basis[idx] = value;
            basisSum[idx] += value;
          }
        }
        basisList.push(basis);
      }

      return { basisList, basisSum };
    }

    render(values) {
      const sensorValues = Array.isArray(values) || ArrayBuffer.isView(values) ? values : [];
      this.lastValues = sensorValues;
      this.fieldSum.fill(0);

      for (const entry of this.sensorBasisEntries) {
        const sensorValue = Number(sensorValues[entry.sensorIndex]);
        if (!Number.isFinite(sensorValue) || sensorValue <= 0) {
          continue;
        }

        const basis = entry.basis;
        for (let i = 0; i < this.gridSize; i++) {
          this.fieldSum[i] += sensorValue * basis[i];
        }
      }

      const pixels = this.imageData.data;

      for (let i = 0, px = 0; i < this.gridSize; i++, px += 4) {
        let rawValue = Number.NaN;

        if (this.totalBasisSum[i] > 0) {
          rawValue = this.fieldSum[i] / this.totalBasisSum[i];
        } else if (this.zeroFillMask[i]) {
          rawValue = 0;
        }

        this.rawField[i] = rawValue;

        if (Number.isFinite(rawValue)) {
          this.displayMask[i] = 1;
          const clampedHeatValue = clamp(rawValue, 0, HEATMAP_LINEAR_MAX_VALUE);
          const normalized = clampedHeatValue / HEATMAP_LINEAR_MAX_VALUE;
          const colorIndex = Math.round(normalized * (HEAT_COLOR_LUT.length / 3 - 1));
          const lutBase = colorIndex * 3;
          pixels[px] = HEAT_COLOR_LUT[lutBase];
          pixels[px + 1] = HEAT_COLOR_LUT[lutBase + 1];
          pixels[px + 2] = HEAT_COLOR_LUT[lutBase + 2];
          pixels[px + 3] = 255;
        } else {
          this.displayMask[i] = 0;
          pixels[px] = 0;
          pixels[px + 1] = 0;
          pixels[px + 2] = 0;
          pixels[px + 3] = 0;
        }
      }

      this.heatCtx.putImageData(this.imageData, 0, 0);
      this.draw();
    }

    draw() {
      const ctx = this.ctx;
      ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
      ctx.fillStyle = FIGURE_BACKGROUND;
      ctx.fillRect(0, 0, this.canvas.width, this.canvas.height);

      const viewport = this.getViewport();
      ctx.save();
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = 'high';
      ctx.drawImage(this.heatCanvas, viewport.x, viewport.y, viewport.size, viewport.size);
      ctx.restore();

      this.drawRegionOutlines(ctx, viewport);
    }

    getViewport() {
      const size = Math.min(this.canvas.width, this.canvas.height) * FIGURE_MARGIN_SCALE;
      return {
        x: (this.canvas.width - size) / 2,
        y: (this.canvas.height - size) / 2,
        size
      };
    }

    normalizedToCanvas(point, viewport) {
      return [
        viewport.x + point[0] * viewport.size,
        viewport.y + point[1] * viewport.size
      ];
    }

    pointInEllipse(x, y, spec) {
      const dx = x - spec.center[0];
      const dy = y - spec.center[1];
      const angle = (Number(spec.angleDeg || 0) * Math.PI) / 180;
      const cosAngle = Math.cos(angle);
      const sinAngle = Math.sin(angle);
      const xr = dx * cosAngle + dy * sinAngle;
      const yr = -dx * sinAngle + dy * cosAngle;
      const xNorm = xr / Math.max(1e-6, Number(spec.rx));
      const yNorm = yr / Math.max(1e-6, Number(spec.ry));
      return xNorm * xNorm + yNorm * yNorm <= 1;
    }

    polygonContainsPoint(x, y, polygonPoints) {
      if (!Array.isArray(polygonPoints) || polygonPoints.length < 3) {
        return false;
      }

      let inside = false;
      for (let i = 0, j = polygonPoints.length - 1; i < polygonPoints.length; j = i++) {
        const xi = polygonPoints[i][0];
        const yi = polygonPoints[i][1];
        const xj = polygonPoints[j][0];
        const yj = polygonPoints[j][1];
        const intersects = ((yi > y) !== (yj > y))
          && (x < ((xj - xi) * (y - yi)) / ((yj - yi) || 1e-6) + xi);

        if (intersects) {
          inside = !inside;
        }
      }

      return inside;
    }

    getHoverInfo(canvasX, canvasY) {
      const viewport = this.getViewport();
      const nx = (canvasX - viewport.x) / viewport.size;
      const ny = (canvasY - viewport.y) / viewport.size;

      if (nx < 0 || nx > 1 || ny < 0 || ny > 1) {
        return null;
      }

      const region = this.getRegionAt(nx, ny);
      if (!region) {
        return null;
      }

      const nearestSensor = this.findNearestSensorPoint(region, nx, ny);
      let sensorText = '';
      let pressureValue = null;

      if (nearestSensor) {
        const sensorId = nearestSensor.sensorIndex + 1;
        sensorText = ` | 传感点 ${sensorId}`;
        pressureValue = Number(this.lastValues[sensorId - 1]);
      }

      if (!Number.isFinite(pressureValue)) {
        pressureValue = this.sampleRawField(nx, ny);
      }

      const pressureText = Number.isFinite(pressureValue)
        ? ` | 压力 ${pressureValue.toFixed(1)}`
        : '';

      return `${HAND_REGION_LABELS[region]}${sensorText}${pressureText}`;
    }

    getRegionAt(nx, ny) {
      const fingerRegions = ['thumb_tip', 'index_tip', 'middle_tip', 'ring_tip', 'little_tip'];

      for (const region of fingerRegions) {
        const spec = this.outlineRegionLayout[region];
        if (spec && this.pointInEllipse(nx, ny, spec)) {
          return region;
        }

        const polygon = this.connectorPolygons[region];
        if (polygon && this.polygonContainsPoint(nx, ny, polygon)) {
          return region;
        }
      }

      const palmSpec = this.outlineRegionLayout.palm;
      if (palmSpec && this.pointInEllipse(nx, ny, palmSpec)) {
        return 'palm';
      }

      return null;
    }

    findNearestSensorPoint(region, nx, ny) {
      const points = this.regionSensorPoints[region] || [];
      let bestPoint = null;
      let bestDistance = Number.POSITIVE_INFINITY;

      for (const point of points) {
        const dx = point.x - nx;
        const dy = point.y - ny;
        const distance = dx * dx + dy * dy;
        if (distance < bestDistance) {
          bestDistance = distance;
          bestPoint = point;
        }
      }

      return bestPoint;
    }

    sampleRawField(nx, ny) {
      const col = Math.round(clamp(nx, 0, 1) * (this.gridWidth - 1));
      const row = Math.round(clamp(ny, 0, 1) * (this.gridHeight - 1));
      const idx = row * this.gridWidth + col;
      if (!this.displayMask[idx]) {
        return null;
      }
      return this.rawField[idx];
    }

    ellipseSupportValue(spec, normal) {
      const n = this.normalizeVector(normal, [1, 0]);
      const cx = spec.center[0];
      const cy = spec.center[1];
      const rx = Math.max(1e-6, Number(spec.rx));
      const ry = Math.max(1e-6, Number(spec.ry));
      const angle = (Number(spec.angleDeg || 0) * Math.PI) / 180;
      const cosAngle = Math.cos(angle);
      const sinAngle = Math.sin(angle);
      const nxLocal = cosAngle * n[0] + sinAngle * n[1];
      const nyLocal = -sinAngle * n[0] + cosAngle * n[1];
      const radial = Math.sqrt((rx * nxLocal) ** 2 + (ry * nyLocal) ** 2);
      return cx * n[0] + cy * n[1] + radial;
    }

    ellipseSupportPoint(spec, normal) {
      const n = this.normalizeVector(normal, [1, 0]);
      const cx = spec.center[0];
      const cy = spec.center[1];
      const rx = Math.max(1e-6, Number(spec.rx));
      const ry = Math.max(1e-6, Number(spec.ry));
      const angle = (Number(spec.angleDeg || 0) * Math.PI) / 180;
      const cosAngle = Math.cos(angle);
      const sinAngle = Math.sin(angle);
      const nxLocal = cosAngle * n[0] + sinAngle * n[1];
      const nyLocal = -sinAngle * n[0] + cosAngle * n[1];
      const denom = Math.sqrt((rx * nxLocal) ** 2 + (ry * nyLocal) ** 2);

      if (denom < 1e-12) {
        return [cx, cy];
      }

      const pxLocal = (rx * rx * nxLocal) / denom;
      const pyLocal = (ry * ry * nyLocal) / denom;

      return [
        cx + cosAngle * pxLocal - sinAngle * pyLocal,
        cy + sinAngle * pxLocal + cosAngle * pyLocal
      ];
    }

    findCommonTangentNormals(specA, specB, sampleCount = 720) {
      const gap = (phi) => {
        const normal = [Math.cos(phi), Math.sin(phi)];
        return this.ellipseSupportValue(specA, normal) - this.ellipseSupportValue(specB, normal);
      };

      const phis = [];
      const values = [];
      for (let i = 0; i <= sampleCount; i++) {
        const phi = -Math.PI + (2 * Math.PI * i) / sampleCount;
        phis.push(phi);
        values.push(gap(phi));
      }

      const roots = [];
      for (let i = 0; i < sampleCount; i++) {
        const p0 = phis[i];
        const p1 = phis[i + 1];
        const v0 = values[i];
        const v1 = values[i + 1];

        if (Math.abs(v0) < 1e-7) {
          roots.push(p0);
          continue;
        }

        if (v0 * v1 > 0) {
          continue;
        }

        let lo = p0;
        let hi = p1;
        let flo = v0;

        for (let iter = 0; iter < 48; iter++) {
          const mid = 0.5 * (lo + hi);
          const fm = gap(mid);

          if (Math.abs(fm) < 1e-7 || Math.abs(hi - lo) < 1e-7) {
            lo = mid;
            hi = mid;
            break;
          }

          if (flo * fm <= 0) {
            hi = mid;
          } else {
            lo = mid;
            flo = fm;
          }
        }

        roots.push(0.5 * (lo + hi));
      }

      const uniqueRoots = [];
      for (const phi of roots) {
        let duplicate = false;
        for (const ref of uniqueRoots) {
          const diff = Math.atan2(Math.sin(phi - ref), Math.cos(phi - ref));
          if (Math.abs(diff) < 1e-3) {
            duplicate = true;
            break;
          }
        }
        if (!duplicate) {
          uniqueRoots.push(phi);
        }
      }

      return uniqueRoots.map((phi) => [Math.cos(phi), Math.sin(phi)]);
    }

    pickTangentSegmentBySide(fingerSpec, palmSpec, side) {
      const normals = this.findCommonTangentNormals(fingerSpec, palmSpec);
      if (normals.length === 0) {
        return null;
      }

      let best = null;
      let bestScore = -1e18;

      for (const normal of normals) {
        const fingerPoint = this.ellipseSupportPoint(fingerSpec, normal);
        const palmPoint = this.ellipseSupportPoint(palmSpec, normal);
        const score = side === 'right' ? fingerPoint[0] : -fingerPoint[0];
        if (score > bestScore) {
          bestScore = score;
          best = [fingerPoint, palmPoint, normal];
        }
      }

      return best;
    }

    ellipseSidePoint(spec, side) {
      return this.ellipseSupportPoint(spec, side === 'left' ? [-1, 0] : [1, 0]);
    }

    intersectLineWithEllipse(spec, p0, direction) {
      const dir = this.normalizeVector(direction, [0, 1]);
      const cx = spec.center[0];
      const cy = spec.center[1];
      const rx = Math.max(1e-6, Number(spec.rx));
      const ry = Math.max(1e-6, Number(spec.ry));
      const angle = (Number(spec.angleDeg || 0) * Math.PI) / 180;
      const cosAngle = Math.cos(angle);
      const sinAngle = Math.sin(angle);
      const relX = p0[0] - cx;
      const relY = p0[1] - cy;
      const px = cosAngle * relX + sinAngle * relY;
      const py = -sinAngle * relX + cosAngle * relY;
      const dx = cosAngle * dir[0] + sinAngle * dir[1];
      const dy = -sinAngle * dir[0] + cosAngle * dir[1];
      const a = (dx * dx) / (rx * rx) + (dy * dy) / (ry * ry);

      if (a < 1e-12) {
        return null;
      }

      const b = 2 * (px * dx / (rx * rx) + py * dy / (ry * ry));
      const c = (px * px) / (rx * rx) + (py * py) / (ry * ry) - 1;
      const disc = b * b - 4 * a * c;
      if (disc < 0) {
        return null;
      }

      const sqrtDisc = Math.sqrt(Math.max(disc, 0));
      const t0 = (-b - sqrtDisc) / (2 * a);
      const t1 = (-b + sqrtDisc) / (2 * a);
      const candidates = [t0, t1].filter((t) => t > 1e-6);
      if (candidates.length === 0) {
        return null;
      }

      const t = Math.min(...candidates);
      return [p0[0] + t * dir[0], p0[1] + t * dir[1]];
    }

    shiftFingerSpecOutward(fingerSpec, palmCenter, shiftDist) {
      const center = fingerSpec.center;
      const direction = this.normalizeVector(
        [center[0] - palmCenter[0], center[1] - palmCenter[1]],
        [0, -1]
      );

      return {
        ...fingerSpec,
        center: [
          center[0] + shiftDist * direction[0],
          center[1] + shiftDist * direction[1]
        ]
      };
    }

    buildOutlineRegionLayout() {
      const outlineLayout = {};
      for (const region of Object.keys(this.regionLayout)) {
        const spec = this.regionLayout[region];
        outlineLayout[region] = {
          ...spec,
          center: [spec.center[0], spec.center[1]]
        };
      }

      const palmSpec = outlineLayout.palm;
      if (!palmSpec) {
        return outlineLayout;
      }

      for (const region of ['thumb_tip', 'index_tip', 'middle_tip', 'ring_tip', 'little_tip']) {
        if (outlineLayout[region]) {
          outlineLayout[region] = this.shiftFingerSpecOutward(
            outlineLayout[region],
            palmSpec.center,
            FINGER_OUTLINE_SHIFT
          );
        }
      }

      return outlineLayout;
    }

    normalizeVector(vector, fallback = [0, -1]) {
      const norm = Math.hypot(vector[0], vector[1]);
      if (norm < 1e-12) {
        const fallbackNorm = Math.hypot(fallback[0], fallback[1]);
        if (fallbackNorm < 1e-12) {
          return [0, -1];
        }
        return [fallback[0] / fallbackNorm, fallback[1] / fallbackNorm];
      }
      return [vector[0] / norm, vector[1] / norm];
    }

    computeTangentAndParallelSegments(fingerSpec, palmSpec, tangentSide, oppositeSideAsTangent = false) {
      const tangentSegment = this.pickTangentSegmentBySide(fingerSpec, palmSpec, tangentSide);
      if (!tangentSegment) {
        return [];
      }

      const [fingerPointTangent, palmPointTangent, tangentNormal] = tangentSegment;
      const fingerPointOther = oppositeSideAsTangent
        ? this.ellipseSupportPoint(fingerSpec, [-tangentNormal[0], -tangentNormal[1]])
        : this.ellipseSidePoint(fingerSpec, tangentSide === 'right' ? 'left' : 'right');

      let tangentDir = this.normalizeVector([
        fingerPointTangent[0] - palmPointTangent[0],
        fingerPointTangent[1] - palmPointTangent[1]
      ], [0, 1]);
      const palmCenter = palmSpec.center;

      if (((palmCenter[0] - fingerPointOther[0]) * tangentDir[0]) + ((palmCenter[1] - fingerPointOther[1]) * tangentDir[1]) < 0) {
        tangentDir = [-tangentDir[0], -tangentDir[1]];
      }

      let palmPointOther = this.intersectLineWithEllipse(palmSpec, fingerPointOther, tangentDir);
      if (!palmPointOther) {
        const projectionLength = ((palmCenter[0] - fingerPointOther[0]) * tangentDir[0])
          + ((palmCenter[1] - fingerPointOther[1]) * tangentDir[1]);
        palmPointOther = [
          fingerPointOther[0] + projectionLength * tangentDir[0],
          fingerPointOther[1] + projectionLength * tangentDir[1]
        ];
      }

      return [
        [palmPointTangent, fingerPointTangent],
        [palmPointOther, fingerPointOther]
      ];
    }

    computeVerticalSegments(fingerSpec, palmSpec) {
      const segments = [];
      const palmCenter = palmSpec.center;

      for (const side of ['left', 'right']) {
        const fingerPoint = this.ellipseSidePoint(fingerSpec, side);
        let verticalDir = [0, 1];
        if (((palmCenter[0] - fingerPoint[0]) * verticalDir[0]) + ((palmCenter[1] - fingerPoint[1]) * verticalDir[1]) < 0) {
          verticalDir = [0, -1];
        }

        let palmPoint = this.intersectLineWithEllipse(palmSpec, fingerPoint, verticalDir);
        if (!palmPoint) {
          palmPoint = [fingerPoint[0], palmCenter[1]];
        }

        segments.push([palmPoint, fingerPoint]);
      }

      return segments;
    }

    getFingerOutlineSegments(outlineLayout) {
      const palmSpec = outlineLayout.palm;
      if (!palmSpec) {
        return {};
      }

      const segments = {};
      const thumbTangentSide = this.handSide === 'left' ? 'right' : 'left';
      const littleTangentSide = this.handSide === 'left' ? 'left' : 'right';

      if (outlineLayout.thumb_tip) {
        segments.thumb_tip = this.computeTangentAndParallelSegments(
          outlineLayout.thumb_tip,
          palmSpec,
          thumbTangentSide,
          true
        );
      }

      if (outlineLayout.little_tip) {
        segments.little_tip = this.computeTangentAndParallelSegments(
          outlineLayout.little_tip,
          palmSpec,
          littleTangentSide,
          false
        );
      }

      for (const region of ['index_tip', 'middle_tip', 'ring_tip']) {
        if (outlineLayout[region]) {
          segments[region] = this.computeVerticalSegments(outlineLayout[region], palmSpec);
        }
      }

      return segments;
    }

    buildFingerZeroFillMask(outlineLayout) {
      const mask = new Uint8Array(this.gridSize);
      const palmSpec = outlineLayout.palm;
      if (!palmSpec) {
        return mask;
      }

      const palmMask = this.buildEllipseRegionMask(palmSpec);
      const palmCenter = palmSpec.center;
      const allSegments = this.getFingerOutlineSegments(outlineLayout);

      for (const region of Object.keys(allSegments)) {
        const segments = allSegments[region];
        if (!Array.isArray(segments) || segments.length !== 2) {
          continue;
        }

        const fingerSpec = outlineLayout[region];
        if (!fingerSpec) {
          continue;
        }

        const fingerMask = this.buildEllipseRegionMask(fingerSpec);
        const [[pPalmA, pFingerA], [pPalmB, pFingerB]] = segments;
        const axis = this.normalizeVector([
          fingerSpec.center[0] - palmCenter[0],
          fingerSpec.center[1] - palmCenter[1]
        ], [0, -1]);
        const tipOnEllipse = this.ellipseSupportPoint(fingerSpec, axis);
        const tipExtension = 0.42 * Math.min(Number(fingerSpec.rx), Number(fingerSpec.ry));
        const tipApex = [
          tipOnEllipse[0] + axis[0] * tipExtension,
          tipOnEllipse[1] + axis[1] * tipExtension
        ];
        const polygon = [pPalmA, pPalmB, pFingerB, tipApex, pFingerA];
        this.connectorPolygons[region] = polygon;

        let idx = 0;
        for (let row = 0; row < this.gridHeight; row++) {
          const gy = this.gridYs[row];
          for (let col = 0; col < this.gridWidth; col++, idx++) {
            if (palmMask[idx] || fingerMask[idx]) {
              continue;
            }
            if (this.polygonContainsPoint(this.gridXs[col], gy, polygon)) {
              mask[idx] = 1;
            }
          }
        }
      }

      return mask;
    }

    drawRegionOutlines(ctx, viewport) {
      const outlineWidth = 1.2 * (viewport.size / 300);
      const connectorWidth = 1.35 * (viewport.size / 300);

      ctx.save();
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.70)';
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';

      for (const region of HAND_REGION_ORDER) {
        const spec = this.outlineRegionLayout[region];
        if (!spec) {
          continue;
        }

        ctx.beginPath();
        ctx.lineWidth = outlineWidth;
        ctx.ellipse(
          viewport.x + spec.center[0] * viewport.size,
          viewport.y + spec.center[1] * viewport.size,
          spec.rx * viewport.size,
          spec.ry * viewport.size,
          (Number(spec.angleDeg || 0) * Math.PI) / 180,
          0,
          Math.PI * 2
        );
        ctx.stroke();
      }

      this.drawFingerContourLines(ctx, viewport, connectorWidth);
      ctx.restore();
    }

    drawFingerContourLines(ctx, viewport, connectorWidth) {
      const palmSpec = this.outlineRegionLayout.palm;
      if (!palmSpec) {
        return;
      }

      const thumbTangentSide = this.handSide === 'left' ? 'right' : 'left';
      const littleTangentSide = this.handSide === 'left' ? 'left' : 'right';

      if (this.outlineRegionLayout.thumb_tip) {
        this.drawSegments(
          ctx,
          this.computeTangentAndParallelSegments(
            this.outlineRegionLayout.thumb_tip,
            palmSpec,
            thumbTangentSide,
            true
          ),
          viewport,
          connectorWidth
        );
      }

      if (this.outlineRegionLayout.little_tip) {
        this.drawSegments(
          ctx,
          this.computeTangentAndParallelSegments(
            this.outlineRegionLayout.little_tip,
            palmSpec,
            littleTangentSide,
            false
          ),
          viewport,
          connectorWidth
        );
      }

      for (const region of ['index_tip', 'middle_tip', 'ring_tip']) {
        if (this.outlineRegionLayout[region]) {
          this.drawSegments(
            ctx,
            this.computeVerticalSegments(this.outlineRegionLayout[region], palmSpec),
            viewport,
            connectorWidth
          );
        }
      }
    }

    drawSegments(ctx, segments, viewport, lineWidth) {
      for (const [pPalm, pFinger] of segments) {
        this.drawLine(ctx, pPalm, pFinger, viewport, lineWidth);
      }
    }

    drawLine(ctx, p0, p1, viewport, lineWidth) {
      const start = this.normalizedToCanvas(p0, viewport);
      const end = this.normalizedToCanvas(p1, viewport);
      ctx.beginPath();
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.68)';
      ctx.lineWidth = lineWidth;
      ctx.moveTo(start[0], start[1]);
      ctx.lineTo(end[0], end[1]);
      ctx.stroke();
    }
  }

  function createHandRenderers({ leftCanvasId = 'canvas-left', rightCanvasId = 'canvas-right' } = {}) {
    return {
      left: new GloveHeatmapRenderer(document.getElementById(leftCanvasId), 'left'),
      right: new GloveHeatmapRenderer(document.getElementById(rightCanvasId), 'right')
    };
  }

  function setupCanvasInteraction({ canvasId, hand, handRenderers, tooltipId = 'tooltip' }) {
    const canvas = document.getElementById(canvasId);
    const tooltip = document.getElementById(tooltipId);
    const renderer = handRenderers[hand];

    if (!canvas || !tooltip || !renderer) {
      return;
    }

    canvas.addEventListener('mousemove', (e) => {
      const rect = canvas.getBoundingClientRect();
      const scaleX = canvas.width / rect.width;
      const scaleY = canvas.height / rect.height;
      const x = (e.clientX - rect.left) * scaleX;
      const y = (e.clientY - rect.top) * scaleY;
      const hoverInfo = renderer.getHoverInfo(x, y);

      if (hoverInfo) {
        tooltip.textContent = hoverInfo;
        tooltip.style.display = 'block';
        tooltip.style.left = `${e.clientX + 10}px`;
        tooltip.style.top = `${e.clientY + 10}px`;
      } else {
        tooltip.style.display = 'none';
      }
    });

    canvas.addEventListener('mouseleave', () => {
      tooltip.style.display = 'none';
    });
  }

  global.TactileHeatmap = {
    GloveHeatmapRenderer,
    createHandRenderers,
    setupCanvasInteraction
  };
})(window);