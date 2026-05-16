function isDisabledEnvFlag(value) {
  return ['0', 'false', 'off', 'no'].includes(String(value || '').trim().toLowerCase());
}

module.exports = {
  isDisabledEnvFlag
};
