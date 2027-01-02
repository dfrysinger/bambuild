#!/usr/bin/env node
import assert from 'node:assert/strict';
import { cleanRecordingTitle } from '../workspace/web/shared/utils.js';
import {
  encodeUiNavHash,
  parseUiNavHash,
  saveUiNavState,
  loadUiNavState,
  clearUiNavState,
  readHistoryPrefs,
  writeHistoryPrefs,
  UI_NAV_STORAGE_KEY,
} from '../workspace/web/shared/ui_nav_state.js';

function makeMockStorage() {
  const map = new Map();
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
  };
}

function makeMockEnv(initialHash = '', sharedStorage = null) {
  const storage = sharedStorage || makeMockStorage();
  const tabStorage = makeMockStorage();
  const locationObj = { pathname: '/', search: '', hash: initialHash };
  const historyObj = {
    replaceState: (_s, _t, url) => {
      const idx = url.indexOf('#');
      locationObj.hash = idx >= 0 ? url.slice(idx) : '';
    },
  };
  return { storage, tabStorage, locationObj, historyObj };
}

// 1. cleanRecordingTitle tests
assert.equal(cleanRecordingTitle('Plate 1.gcode_Fluted Dispenser - Option A.gcode.3mf'), 'Fluted Dispenser - Option A');
assert.equal(cleanRecordingTitle('plate_2.gcode_Head_and_lids.3mf'), 'Head and lids');
assert.equal(cleanRecordingTitle('foo/bar/Plate 3.gcode_Sensor_Bracket_v4.gcode'), 'Sensor Bracket v4');
assert.equal(cleanRecordingTitle('Simple Name'), 'Simple Name');
assert.equal(cleanRecordingTitle('', 'clip_123'), 'clip_123');
assert.equal(cleanRecordingTitle('Plate 1.gcode_.3mf', 'fallback'), 'Plate 1.gcode_.3mf');

// 2. Hash encode / decode round-trips
assert.equal(encodeUiNavHash({ surface: 'history' }), '#history');
assert.equal(encodeUiNavHash({ surface: 'history', printerId: 'p3c', clipId: 'print_20270101_052500' }), '#history/p3c/print_20270101_052500');
assert.equal(encodeUiNavHash({ surface: 'history-slicer', printerId: 'p3c', clipId: 'print_1' }), '#history-slicer/p3c/print_1');
assert.equal(encodeUiNavHash({ surface: 'dashboard', printerId: 'p1s-default' }), '#dashboard/p1s-default');
assert.equal(encodeUiNavHash({ surface: 'print' }), '#print');
assert.equal(encodeUiNavHash({ surface: 'printers', mode: 'select' }), '#printers');
assert.equal(encodeUiNavHash({ surface: 'mob-drawer', drawer: 'left' }), '');
assert.equal(encodeUiNavHash({ surface: 'unknown' }), '');

assert.deepEqual(parseUiNavHash('#history/p3c/print_1'), { surface: 'history', printerId: 'p3c', clipId: 'print_1' });
assert.deepEqual(parseUiNavHash('#history-slicer/p3c/print_1'), { surface: 'history-slicer', printerId: 'p3c', clipId: 'print_1' });
assert.deepEqual(parseUiNavHash('#dashboard/p1s'), { surface: 'dashboard', printerId: 'p1s' });
assert.deepEqual(parseUiNavHash('#print'), { surface: 'print' });
assert.deepEqual(parseUiNavHash('#printers'), { surface: 'printers' });
assert.equal(parseUiNavHash('#invalid/foo'), null);

// 3. save / load / clear with hash + localStorage fallback & tab isolation
{
  const env = makeMockEnv();
  saveUiNavState({ surface: 'history', printerId: 'p3c', clipId: 'print_1', t: 42.34, filterPrinter: 'p3c' }, env);
  assert.equal(env.locationObj.hash, '#history/p3c/print_1');
  const loaded = loadUiNavState(env);
  assert.equal(loaded.surface, 'history');
  assert.equal(loaded.printerId, 'p3c');
  assert.equal(loaded.clipId, 'print_1');
  assert.equal(loaded.t, 42.3);
  assert.equal(loaded.filterPrinter, 'p3c');

  // Two desktop tabs on the SAME clip keep isolated seek times via tabStorage!
  const tab2 = makeMockEnv('', env.storage);
  saveUiNavState({ surface: 'history', printerId: 'p3c', clipId: 'print_1', t: 99.5, filterPrinter: 'p1s' }, tab2);
  assert.equal(loadUiNavState(env).t, 42.3, 'tab 1 must retain its own seek time');
  assert.equal(loadUiNavState(tab2).t, 99.5, 'tab 2 must retain its own seek time');

  // Fresh desktop tab pasted with an explicit deep-link hash does NOT inherit another tab's seek time from localStorage!
  const freshDeepLink = { storage: env.storage, tabStorage: makeMockStorage(), locationObj: { pathname: '/', search: '', hash: '#history/p3c/print_1' } };
  assert.equal(loadUiNavState(freshDeepLink).t, undefined, 'fresh deep-link tab must not inherit shared seek time');

  // Printers List mode 'select' survives #printers reload without being clobbered to 'dashboard'
  const prEnv = makeMockEnv();
  saveUiNavState({ surface: 'printers', mode: 'select' }, prEnv);
  assert.equal(prEnv.locationObj.hash, '#printers');
  assert.equal(loadUiNavState(prEnv).mode, 'select');

  // iOS PWA bare '/' reload restores from localStorage when tabStorage is empty
  const pwaReload = { storage: env.storage, tabStorage: makeMockStorage(), locationObj: { pathname: '/', search: '', hash: '' } };
  const fromLs = loadUiNavState(pwaReload);
  assert.equal(fromLs.surface, 'history');
  assert.equal(fromLs.clipId, 'print_1');

  // Separate desktop tab with #dashboard/p1s is NOT hijacked by storage's #history state
  const otherTab = { storage: env.storage, tabStorage: makeMockStorage(), locationObj: { pathname: '/', search: '', hash: '#dashboard/p1s' } };
  const fromHash = loadUiNavState(otherTab);
  assert.equal(fromHash.surface, 'dashboard');
  assert.equal(fromHash.printerId, 'p1s');
  assert.equal(fromHash.clipId, undefined);

  // Corrupted storage degrades gracefully without throwing
  env.storage.setItem(UI_NAV_STORAGE_KEY, '{not-json');
  assert.equal(loadUiNavState({ storage: env.storage, tabStorage: makeMockStorage(), locationObj: { hash: '' } }), null);

  clearUiNavState(env);
  assert.equal(env.locationObj.hash, '');
  assert.equal(loadUiNavState(env), null);
}

// 4. History preferences persistence
{
  const { storage } = makeMockEnv();
  assert.deepEqual(readHistoryPrefs(storage), { layout: 'split', pinnedTooltip: false, hiddenSeries: [] });
  writeHistoryPrefs({ layout: 'stack', pinnedTooltip: true, hiddenSeries: ['fa', 'fc'] }, storage);
  assert.deepEqual(readHistoryPrefs(storage), { layout: 'stack', pinnedTooltip: true, hiddenSeries: ['fa', 'fc'] });
}

console.log('PASS test_history_and_nav_state');
