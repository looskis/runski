// GitHub provides the cache runtime to JavaScript steps. Keep the credentials
// inside this action, never write them into the following steps' GITHUB_ENV.
'use strict';
const {spawn, spawnSync} = require('node:child_process');
const {appendFileSync} = require('node:fs');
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
const cwd = input('working-directory') || '.';
const recipe = ['-I', '-B', path.join(__dirname, 'recipe.py')];

function lintEnvironment() {
  // Allowlist the build settings independently of the image and Actions runtime.
  const lint = {LINT_FUNCTION: 'rust_lint', LINT_JOBS: input('lint-jobs') || '6'};
  for (const name of [
    'PATH', 'HOME', 'USER', 'LANG', 'TMPDIR', 'RUSTUP_HOME', 'RUSTUP_TOOLCHAIN',
    'CARGO_HOME', 'CARGO_INCREMENTAL', 'CARGO_PROFILE_DEV_DEBUG', 'CARGO_PROFILE_TEST_DEBUG',
    'CARGO_TERM_COLOR',
  ]) {
    if (process.env[name]) lint[name] = process.env[name];
  }
  for (const name of ['lint-script', 'lint-script-sha256', 'lint-policy', 'lint-policy-sha256', 'lint-crate']) {
    const value = input(name);
    if (!value) throw new Error('Missing required parallel lint input: ' + name);
    lint[name.toUpperCase().replaceAll('-', '_')] = value;
  }
  return lint;
}

function run(label, command, args, environment) {
  // A failed launch must still let the other process finish.
  return new Promise(resolve => {
    const failed = () => {
      console.error('Unable to start ' + label);
      resolve(1);
    };
    try {
      const child = spawn(command, args, {cwd, env: environment, stdio: 'inherit'});
      child.once('error', failed);
      child.once('close', code => {
        console.log(label + ' ' + (code === 0 ? 'passed' : 'failed'));
        resolve(code ?? 1);
      });
    } catch {
      failed();
    }
  });
}

async function main() {
  const parallel = input('parallel-lint') || 'false';
  if (parallel === 'false') {
    const result = spawnSync('python3', recipe, {cwd, env, stdio: 'inherit'});
    if (result.error) throw result.error;
    process.exitCode = result.status ?? 1;
    return false;
  }
  if (parallel !== 'true') throw new Error('parallel-lint must be true or false');
  const lintEnv = lintEnvironment();
  const lint = ['-n', '3', 'python3', '-I', '-B', path.join(__dirname, '..', 'lint', 'schedule.py')];
  const [imageStatus, lintStatus] = await Promise.all([
    run('Image build', 'python3', recipe, env),
    run('Rust lint', 'nice', lint, lintEnv),
  ]);
  process.exitCode = imageStatus || lintStatus;
  return lintStatus === 0;
}

main().then(passed => {
  if (process.env.GITHUB_OUTPUT) {
    appendFileSync(process.env.GITHUB_OUTPUT, 'lint-passed=' + passed + '\n');
  }
}).catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
