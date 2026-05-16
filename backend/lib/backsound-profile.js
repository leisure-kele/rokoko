const DESIGN_VERSION = 'collector_spread_signature_v2';
const MAX_COLLECTOR_COUNT = 8;
const DEFAULT_BACKSOUND_PROFILE = Object.freeze({
  collectorId: 'collector_01',
  signatureSeed: 20260428,
  backsoundUrl: '/sources/backsound/collector_01.mp3',
  designVersion: DESIGN_VERSION,
  signatureStartS: 0.5,
  signatureDurationS: 2.5,
  matchBandHz: [3500, 14500]
});

function parseNumber(value) {
  const parsed = typeof value === 'string' && value.trim() !== ''
    ? Number.parseFloat(value)
    : value;
  return Number.isFinite(parsed) ? parsed : null;
}

function parseHeaderString(headers, headerName) {
  const rawValue = headers[headerName];
  return typeof rawValue === 'string' ? rawValue.trim() : '';
}

function parseHeaderNumber(headers, headerName) {
  return parseNumber(headers[headerName]);
}

function isValidCollectorId(collectorId) {
  const match = /^collector_(\d{2})$/.exec(String(collectorId || '').trim());
  if (!match) {
    return false;
  }
  const index = Number.parseInt(match[1], 10);
  return index >= 1 && index <= MAX_COLLECTOR_COUNT;
}

function normalizeBacksoundProfile(rawProfile) {
  const profile = rawProfile && typeof rawProfile === 'object' ? rawProfile : null;
  if (!profile) {
    throw new Error('missing backsound profile');
  }

  const collectorId = typeof profile.collectorId === 'string' ? profile.collectorId.trim() : '';
  if (!isValidCollectorId(collectorId)) {
    throw new Error(`invalid backsound collectorId: ${collectorId || 'empty'}`);
  }

  const signatureSeed = parseNumber(profile.signatureSeed);
  const signatureStartS = parseNumber(profile.signatureStartS);
  const signatureDurationS = parseNumber(profile.signatureDurationS);
  const matchBandHz = Array.isArray(profile.matchBandHz) ? profile.matchBandHz.map(parseNumber) : [];
  const backsoundUrl = typeof profile.backsoundUrl === 'string' ? profile.backsoundUrl.trim() : '';
  const designVersion = typeof profile.designVersion === 'string' ? profile.designVersion.trim() : '';
  const expectedUrl = `/sources/backsound/${collectorId}.mp3`;

  if (!Number.isFinite(signatureSeed)) {
    throw new Error('invalid backsound signatureSeed');
  }
  if (!backsoundUrl || backsoundUrl !== expectedUrl) {
    throw new Error(`invalid backsoundUrl for ${collectorId}`);
  }
  if (designVersion !== DESIGN_VERSION) {
    throw new Error(`invalid backsound designVersion: ${designVersion || 'empty'}`);
  }
  if (!Number.isFinite(signatureStartS) || signatureStartS < 0) {
    throw new Error('invalid backsound signatureStartS');
  }
  if (!Number.isFinite(signatureDurationS) || signatureDurationS <= 0) {
    throw new Error('invalid backsound signatureDurationS');
  }
  if (
    matchBandHz.length < 2
    || !Number.isFinite(matchBandHz[0])
    || !Number.isFinite(matchBandHz[1])
    || matchBandHz[0] <= 0
    || matchBandHz[1] <= matchBandHz[0]
  ) {
    throw new Error('invalid backsound matchBandHz');
  }

  return {
    collectorId,
    signatureSeed,
    backsoundUrl,
    designVersion,
    signatureStartS,
    signatureDurationS,
    matchBandHz: [matchBandHz[0], matchBandHz[1]],
    playRequestUnixMs: parseNumber(profile.playRequestUnixMs),
    playResolvedUnixMs: parseNumber(profile.playResolvedUnixMs)
  };
}

function parseBacksoundProfileHeaders(headers) {
  return normalizeBacksoundProfile({
    collectorId: parseHeaderString(headers, 'x-backsound-collector-id'),
    signatureSeed: parseHeaderNumber(headers, 'x-backsound-seed'),
    backsoundUrl: parseHeaderString(headers, 'x-backsound-url'),
    designVersion: parseHeaderString(headers, 'x-backsound-design-version'),
    signatureStartS: parseHeaderNumber(headers, 'x-backsound-signature-start-s'),
    signatureDurationS: parseHeaderNumber(headers, 'x-backsound-signature-duration-s'),
    matchBandHz: [
      parseHeaderNumber(headers, 'x-backsound-match-band-low-hz'),
      parseHeaderNumber(headers, 'x-backsound-match-band-high-hz')
    ],
    playRequestUnixMs: parseHeaderNumber(headers, 'x-backsound-play-request-unix-ms'),
    playResolvedUnixMs: parseHeaderNumber(headers, 'x-backsound-play-resolved-unix-ms')
  });
}

module.exports = {
  DESIGN_VERSION,
  MAX_COLLECTOR_COUNT,
  DEFAULT_BACKSOUND_PROFILE,
  isValidCollectorId,
  normalizeBacksoundProfile,
  parseBacksoundProfileHeaders
};
