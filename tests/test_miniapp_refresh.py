import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="node недоступен")
def test_refresh_button_tracks_request_and_prevents_repeated_clicks():
    source = Path(__file__).resolve().parents[1] / "app" / "miniapp_static" / "assets" / "desk.js"
    script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const js = fs.readFileSync(process.argv[1], 'utf8');
const c = vm.createContext({
  refreshState: 'idle', refreshResetTimer: 0, tab: 'overview', currentChat: null,
  desk: {querySelector: () => null}, icon: name => '<svg>' + name + '</svg>',
  clearTimeout: () => {}, setTimeout: () => 1
});
vm.runInContext(js.slice(js.indexOf('const refreshStates ='), js.indexOf('function hero(')), c);
(async () => {
  let count = 0, finish;
  c.loadPanel = () => {count++; return new Promise(resolve => {finish = resolve;});};
  const first = c.refreshScreen();
  assert.equal(c.refreshState, 'loading');
  assert.match(c.refreshButton(), /aria-busy="true" disabled/);
  await c.refreshScreen(); // second click while the first request is pending
  assert.equal(count, 1);
  finish('ok');
  await first;
  assert.equal(c.refreshState, 'ok');
  assert.match(c.refreshButton(), /Готово/);
  c.loadPanel = async () => 'partial';
  await c.refreshScreen();
  assert.equal(c.refreshState, 'partial');
  c.loadPanel = async () => {throw new Error('network');};
  await c.refreshScreen();
  assert.equal(c.refreshState, 'error');
  c.tab = 'chats'; c.currentChat = 'chat';
  c.openChat = async (id, opts) => {assert.equal(id, 'chat'); assert.equal(opts.mark, false); return 'ok';};
  await c.refreshScreen();
  assert.equal(c.refreshState, 'ok');
})().catch(err => {console.error(err); process.exit(1);});
"""
    result = subprocess.run(["node", "-e", script, str(source)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
