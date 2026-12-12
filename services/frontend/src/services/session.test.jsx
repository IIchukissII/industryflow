// SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { describe, test, expect } from 'vitest';
import { assertOwnOriginPath, signOut } from './session';

const NOTEBOOKS = 'https://nb.example.com';

function recorder() {
  const calls = [];
  return {
    calls,
    origin: NOTEBOOKS,
    fetchImpl: async (url, opts) => { calls.push(['hub', url, opts]); },
    post: async (url) => { calls.push(['platform', url]); },
  };
}

// Sign-out is chained (ADR-0014 dec 7): the hub is signed out of first, which stops the user's
// environments and so revokes their capabilities at once (ADR-0012 dec 6).
describe('signOut', () => {
  test('logs out of the notebook hub before the platform session ends', async () => {
    const r = recorder();
    await signOut(r);
    expect(r.calls.map((c) => c.slice(0, 2))).toEqual([
      ['hub', `${NOTEBOOKS}/logout`],
      ['platform', '/auth/logout'],
    ]);
    // The notebook origin's cookies, and an answer the platform page cannot read.
    expect(r.calls[0][2]).toMatchObject({ credentials: 'include', mode: 'no-cors' });
  });

  test('a browser that never entered notebooks only signs out of the platform', async () => {
    const r = recorder();
    r.origin = null;
    await signOut(r);
    expect(r.calls).toEqual([['platform', '/auth/logout']]);
  });

  test('a hub that cannot be reached does not stop the platform logout', async () => {
    const r = recorder();
    r.fetchImpl = async () => { throw new TypeError('network'); };
    await signOut(r);
    expect(r.calls).toEqual([['platform', '/auth/logout']]);
  });

  test('a failed platform logout does not throw out of sign-out', async () => {
    const r = recorder();
    r.post = async () => { throw new Error('500'); };
    await expect(signOut(r)).resolves.toBeUndefined();
  });
});

// Credentials go only to this origin (ADR-0047 dec 1).
describe('assertOwnOriginPath', () => {
  test.each(['/api/models', '/auth/refresh', '/'])('lets a path of this origin through: %s', (path) => {
    expect(() => assertOwnOriginPath(path)).not.toThrow();
  });

  test.each(['//evil.example/api', '/\\evil.example/api', 'https://evil.example/api', 'api/models', ''])(
    'refuses what a browser reads as another host, or no path: %s', (path) => {
      expect(() => assertOwnOriginPath(path)).toThrow(TypeError);
    },
  );
});
