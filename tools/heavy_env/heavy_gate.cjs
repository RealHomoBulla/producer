/* HEAVY-TWO, the Node half: preloaded into every Node process of a Worker tab through NODE_OPTIONS (tools/worker.py launch).
 *
 * A heavy command line (vitest over many files, tsc, vite build, playwright test) takes one of the two machine slots before
 * the program starts; a headless browser takes one just before it is spawned and gives it back when the last one exits.
 * A Node process cannot hold a flock, so `tools/heavy.py acquire --for <pid>` waits in line and leaves a keeper that holds
 * the slot. A normal end writes the keeper's release file; a killed Node writes nothing, so the keeper holds on until the
 * processes it started are gone. The rules live in tools/heavy.py. A fault leaves the process running ungated.
 */
'use strict';

(function install() {
  if (process.platform === 'win32' || String(process.env.PRODUCER_HEAVY_GATE || '').toLowerCase() === 'off') return;
  const path = require('path');
  const childProcess = require('child_process');
  const fs = require('fs');
  const { isMainThread } = require('worker_threads');
  const HEAVY = path.join(__dirname, '..', 'heavy.py');
  const spawnSync = childProcess.spawnSync;

  function acquire(request) {
    const done = spawnSync('python3', [HEAVY, 'acquire', '--for', String(process.pid), '--reply-fd', '3'],
      { input: JSON.stringify(request), stdio: ['pipe', 'inherit', 'inherit', 'pipe'], encoding: 'utf8' });
    if (done.signal) {
      process.stderr.write(`heavy: stopped while waiting in line (${done.signal})\n`);
      process.exit(1);
    }
    if (done.error || done.status !== 0) {
      process.stderr.write('heavy: gate unavailable; running ungated\n');
      return null;
    }
    const line = String(done.output[3] || '').trim();
    return line ? JSON.parse(line) : null;
  }

  function release(got) {
    try { fs.writeFileSync(got.release, ''); } catch (error) { /* no folder, no slot to give back */ }
  }

  /* the heavy command line itself */
  const script = process.argv[1] || '';
  if (isMainThread && /^(vitest(\.mjs)?|tsc(\.js)?|vite(\.js)?|playwright|cli\.js)$/.test(path.basename(script))
      && /vitest|tsc|typescript|vite|playwright/.test(script)) {
    const got = acquire({ kind: 'node', script, args: process.argv.slice(2), nodeFlags: process.execArgv,
      cwd: process.cwd() });
    if (got && Number.isInteger(got.exit)) process.exit(got.exit < 0 ? 128 - got.exit : got.exit);
    if (got) {
      process.env.PRODUCER_HEAVY_HELD = String(process.pid);
      process.once('exit', () => release(got));      /* never runs when this process is killed */
    }
  }

  /* a headless browser started from any Node script */
  const looksHeadless = (argv) => Array.isArray(argv) && argv.some((a) => /headless/.test(String(a)));
  let browsers = 0;
  let kept = null;

  function take(argv) {
    if (kept) return;
    const got = acquire({ kind: 'browser', argv: argv.map(String), cwd: process.cwd() });
    if (got) {
      kept = got;
      process.env.PRODUCER_HEAVY_HELD = String(process.pid);
    }
  }

  function drop() {
    if (!kept) return;
    /* The slot goes back NOW, not through the release file: the keeper looks once per KEEP_SECONDS (0.5 s), and a
       Node walk that starts its next browser inside that window was told «already inside» and ran ungated. The
       signal itself goes through tools/safe_kill.py: `heavy.py release` proves the pid is this run's keeper by its
       own command line, so a wrong number is refused instead of killed. The release file stays for the heavy
       command line's `exit` hook, where the process is already on its way out. */
    spawnSync('python3', [HEAVY, 'release', '--keeper', String(kept.keeper), '--for', String(process.pid)],
      { stdio: ['ignore', 'ignore', 'ignore'], encoding: 'utf8' });
    kept = null;
    if (process.env.PRODUCER_HEAVY_HELD === String(process.pid)) delete process.env.PRODUCER_HEAVY_HELD;
  }

  const proto = childProcess.ChildProcess && childProcess.ChildProcess.prototype;
  if (proto && typeof proto.spawn === 'function') {
    const spawn = proto.spawn;
    proto.spawn = function heavySpawn(options) {
      if (!options || !looksHeadless(options.args)) return spawn.apply(this, arguments);
      take([options.file, ...options.args.slice(1)]);
      const result = spawn.apply(this, arguments);
      if (kept) {
        browsers += 1;
        let ended = false;
        const end = () => {
          if (ended) return;
          ended = true;
          browsers -= 1;
          if (browsers === 0) drop();
        };
        this.once('exit', end);
        this.once('error', end);
      }
      return result;
    };
  }
  for (const name of ['spawnSync', 'execFileSync']) {
    const original = childProcess[name];
    childProcess[name] = function heavySync(file, args) {
      if (!looksHeadless(args)) return original.apply(this, arguments);
      take([file, ...args]);
      try {
        return original.apply(this, arguments);
      } finally {
        if (browsers === 0) drop();
      }
    };
  }
  require('module').syncBuiltinESMExports();
})();
