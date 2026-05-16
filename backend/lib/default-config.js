const fs = require('fs');
const path = require('path');

function parseScalar(value) {
  const text = value.trim();
  if (text === 'true') return true;
  if (text === 'false') return false;
  if (/^-?\d+(?:\.\d+)?$/.test(text)) return Number(text);
  if (text.startsWith('[') && text.endsWith(']')) {
    const inner = text.slice(1, -1).trim();
    return inner ? inner.split(',').map((item) => parseScalar(item)) : [];
  }
  if (
    (text.startsWith('"') && text.endsWith('"'))
    || (text.startsWith("'") && text.endsWith("'"))
  ) {
    return text.slice(1, -1);
  }
  return text;
}

function parseSimpleYaml(text) {
  const root = {};
  const stack = [{ indent: -1, value: root }];

  text.split(/\r?\n/).forEach((line) => {
    const withoutComment = line.split('#', 1)[0].replace(/\s+$/, '');
    if (!withoutComment.trim()) {
      return;
    }

    const indent = withoutComment.length - withoutComment.trimStart().length;
    const trimmed = withoutComment.trim();
    const match = /^([^:]+):(.*)$/.exec(trimmed);
    if (!match) {
      throw new Error(`无效配置行: ${line}`);
    }

    while (indent <= stack[stack.length - 1].indent) {
      stack.pop();
    }

    const key = match[1].trim();
    const rawValue = match[2].trim();
    const parent = stack[stack.length - 1].value;

    if (!rawValue) {
      parent[key] = {};
      stack.push({ indent, value: parent[key] });
      return;
    }

    parent[key] = parseScalar(rawValue);
  });

  return root;
}

function loadDefaultConfig(repoRoot) {
  const configPath = path.join(repoRoot, 'config', 'default.yaml');
  return parseSimpleYaml(fs.readFileSync(configPath, 'utf8'));
}

function getConfigValue(config, dottedPath) {
  return dottedPath.split('.').reduce((value, key) => (
    value && typeof value === 'object' ? value[key] : undefined
  ), config);
}

function requireConfigValue(config, dottedPath) {
  const value = getConfigValue(config, dottedPath);
  if (value === undefined || value === null || value === '') {
    throw new Error(`缺少配置项: ${dottedPath}`);
  }
  return value;
}

module.exports = {
  loadDefaultConfig,
  requireConfigValue
};
