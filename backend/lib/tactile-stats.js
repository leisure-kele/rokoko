/**
 * 触觉传感器压力统计
 *
 * 维护左右手各区域（手掌、指尖、指节等）对应的传感器矩阵 ID，
 * 基于 256 字节压力数组汇总每个区域的峰值/总和，供热力图 UI 与
 * 录制元数据使用。
 */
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

function flattenSensorIds(regionSensorMatrixIds) {
  const sensorIds = new Set();

  Object.values(regionSensorMatrixIds).forEach((sensorMatrix) => {
    sensorMatrix.forEach((row) => {
      row.forEach((sensorId) => {
        const normalizedId = Number.parseInt(sensorId, 10);
        if (Number.isFinite(normalizedId) && normalizedId > 0) {
          sensorIds.add(normalizedId);
        }
      });
    });
  });

  return Array.from(sensorIds).sort((a, b) => a - b);
}

const PARTICIPATING_SENSOR_IDS = {
  left: flattenSensorIds(LEFT_HAND_REGION_SENSOR_MATRIX_IDS),
  right: flattenSensorIds(RIGHT_HAND_REGION_SENSOR_MATRIX_IDS)
};

function getHandKey(deviceName) {
  if (deviceName === '左手' || deviceName === 'left') {
    return 'left';
  }

  if (deviceName === '右手' || deviceName === 'right') {
    return 'right';
  }

  return null;
}

function getParticipatingSensorValues(deviceName, pressureData) {
  const handKey = getHandKey(deviceName);
  const sensorIds = handKey ? PARTICIPATING_SENSOR_IDS[handKey] : [];
  const values = [];

  sensorIds.forEach((sensorId) => {
    const sensorValue = Number(pressureData[sensorId - 1]);
    if (Number.isFinite(sensorValue)) {
      values.push(sensorValue);
    }
  });

  return values;
}

function calculatePressureStats(deviceName, pressureData) {
  const participatingValues = getParticipatingSensorValues(deviceName, pressureData);

  if (participatingValues.length === 0) {
    return {
      max: 0,
      min: 0,
      avg: 0
    };
  }

  const sum = participatingValues.reduce((accumulator, value) => accumulator + value, 0);

  return {
    max: Math.max(...participatingValues),
    min: Math.min(...participatingValues),
    avg: Math.round(sum / participatingValues.length)
  };
}

module.exports = {
  calculatePressureStats,
  PARTICIPATING_SENSOR_IDS
};