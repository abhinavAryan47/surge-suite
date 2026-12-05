import test from 'node:test';
import assert from 'node:assert/strict';
import { loadWorkspaceDmMessages, saveWorkspaceDmMessages } from './dmStorage.js';

function createMemoryStorage() {
  const store = new Map();
  return {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
}

test('rapid workspace switch never leaks wsA messages into wsB storage', () => {
  const storage = createMemoryStorage();
  const wsAMessages = [{ role: 'user', content: 'Secret A' }];

  // Valid save for wsA
  assert.equal(saveWorkspaceDmMessages('wsA', 'wsA', wsAMessages, storage), true);

  // Simulated race: activeWorkspaceId changed to wsB while state still belongs to wsA
  assert.equal(saveWorkspaceDmMessages('wsB', 'wsA', wsAMessages, storage), false);

  assert.deepEqual(loadWorkspaceDmMessages('wsA', storage), wsAMessages);
  assert.deepEqual(loadWorkspaceDmMessages('wsB', storage), []);
});
