// GitHub provides the cache runtime to JavaScript steps. Keep the credentials
// inside this action, never write them into the following steps' GITHUB_ENV.
'use strict';
const {spawnSync} = require('node:child_process');
const path = require('node:path');

const input = name => (process.env['INPUT_' + name.toUpperCase()] || '').trim();
const env = {};
for (const name of [
  'PATH', 'HOME', 'USER', 'LANG', 'TMPDIR', 'DOCKER_CONFIG', 'DOCKER_CONTEXT',
  'DOCKER_HOST', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH', 'BUILDX_BUILDER',
  'BUILDX_CONFIG', 'GITHUB_ACTIONS', 'GITHUB_REPOSITORY', 'GITHUB_REF',
  'GITHUB_EVENT_NAME', 'GITHUB_EVENT_PATH', 'ACTIONS_RESULTS_URL', 'ACTIONS_RUNTIME_TOKEN',
]) {
  if (process.env[name]) env[name] = process.env[name];
}
for (const name of [
  'dockerfile', 'dockerfile-sha256', 'target', 'tag', 'jobs', 'cold',
  'cache', 'cache-mode', 'cache-scope',
]) {
  env['IMAGE_' + name.toUpperCase().replaceAll('-', '_')] = input(name);
}
const result = spawnSync('python3', ['-I', '-B', path.join(__dirname, 'recipe.py')], {
  cwd: input('working-directory') || '.', env, stdio: 'inherit',
});
if (result.error) throw result.error;
process.exitCode = result.status ?? 1;
