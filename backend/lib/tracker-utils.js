const HEAD_Z_NORMALIZATION_CALIBRATION = 'openxr_head_z_flipped_to_core_world';

function normalizeTrackerRole(role) {
  if (typeof role !== 'string') {
    return '';
  }
  const normalized = role.trim().toLowerCase();
  return normalized === 'chest' ? 'head' : normalized;
}

function parseNumber(value) {
  const parsed = typeof value === 'string' && value.trim() !== ''
    ? Number.parseFloat(value)
    : value;
  return Number.isFinite(parsed) ? parsed : Number.NaN;
}

function isManusTrackerStreamRecord(record) {
  const source = String(record?.source || '').trim().toLowerCase();
  const pipeline = String(record?.pipeline || '').trim().toLowerCase();
  return source === 'manus_core_tracker_stream' || pipeline === 'manus_tracker_stream';
}

function isRawFedCoreHeadTracker(record) {
  const role = normalizeTrackerRole(record?.role);
  const trackerId = String(record?.trackerId || '').trim().toLowerCase();
  const userId = parseNumber(record?.userId);
  return role === 'head' && trackerId.startsWith('vive_') && (!Number.isFinite(userId) || userId === 0);
}

function normalizeRawFedCoreHeadTracker(record) {
  if (!isRawFedCoreHeadTracker(record) || record?.calibration === HEAD_Z_NORMALIZATION_CALIBRATION) {
    return record;
  }

  const position = record?.position || {};
  const z = parseNumber(position.z);
  if (!Number.isFinite(z)) {
    return record;
  }

  return {
    ...record,
    role: normalizeTrackerRole(record.role),
    originalRole: record.originalRole || (String(record.role || '').trim().toLowerCase() === 'chest' ? 'chest' : undefined),
    calibration: HEAD_Z_NORMALIZATION_CALIBRATION,
    derivedFrom: record.derivedFrom || 'openxr_stage_head_tracker',
    position: {
      ...position,
      z: -z
    }
  };
}

function isAuthoritativeCoreTrackerRecord(record) {
  if (!isManusTrackerStreamRecord(record)) {
    return false;
  }

  const role = normalizeTrackerRole(record?.role);
  if (role !== 'left_wrist' && role !== 'right_wrist') {
    return true;
  }

  const trackerId = String(record?.trackerId || '').trim().toLowerCase();
  const userId = parseNumber(record?.userId);
  return Number.isFinite(userId) && userId > 0 && trackerId !== '' && !trackerId.startsWith('vive_');
}

function filterAuthoritativeTrackerRecords(records) {
  if (!Array.isArray(records) || records.length === 0) {
    return [];
  }

  return records
    .filter(isAuthoritativeCoreTrackerRecord)
    .map(normalizeRawFedCoreHeadTracker);
}

module.exports = {
  HEAD_Z_NORMALIZATION_CALIBRATION,
  normalizeTrackerRole,
  isManusTrackerStreamRecord,
  isAuthoritativeCoreTrackerRecord,
  filterAuthoritativeTrackerRecords,
  normalizeRawFedCoreHeadTracker
};
