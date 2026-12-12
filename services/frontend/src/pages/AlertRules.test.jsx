// SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { describe, test, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import AlertRules from './AlertRules';

// Drift surfaces through the statistical alert lane: a rule binds a model and a threshold
// (ADR-0021 dec 2).

let saved;

function respond(body, status = 200) {
  return Promise.resolve({ ok: status < 400, status, json: () => Promise.resolve(body) });
}

vi.mock('../services/http', () => ({
  default: (path, init = {}) => {
    if (path === '/api/alert-rules' && init.method === 'POST') {
      saved.push(JSON.parse(init.body));
      return respond({ rule_id: 'r1' }, 201);
    }
    if (path.startsWith('/api/alert-rules')) return respond([]);
    if (path === '/api/cache/sensors') return respond({ sensors: {} });
    if (path === '/api/equipment') return respond([]);
    if (path === '/api/models') return respond({ models: [{ model_id: 'm1', model_name: 'bearing-wear', status: 'active' }] });
    return respond({}, 404);
  },
}));

vi.mock('../utils/roles', async (orig) => ({ ...(await orig()), canWrite: () => true }));

beforeEach(() => { saved = []; });

async function driftRule({ model = 'm1', share = '0.4' } = {}) {
  render(<AlertRules />);
  fireEvent.click(await screen.findByRole('button', { name: 'New rule' }));
  fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'bearing drift' } });
  fireEvent.change(screen.getByLabelText('Sensor pattern'), { target: { value: 'vib_*' } });
  fireEvent.click(screen.getByRole('button', { name: 'Model drift' }));
  const select = await screen.findByLabelText('Model to watch');
  await screen.findByRole('option', { name: /bearing-wear/ });
  fireEvent.change(select, { target: { value: model } });
  fireEvent.change(screen.getByLabelText('Drifted share that fires'), { target: { value: share } });
  fireEvent.submit(select.closest('form'));
}

describe('model-drift rule (ADR-0021 dec 2)', () => {
  test('is sent in the statistical lane, bound to its model and threshold', async () => {
    await driftRule();
    await waitFor(() => expect(saved).toHaveLength(1));
    expect(saved[0]).toMatchObject({ detection_type: 'statistical', model_id: 'm1', threshold: 0.4 });
  });

  test('is not sent without the model it watches', async () => {
    await driftRule({ model: '' });
    expect(await screen.findByText('Choose the model this drift rule watches.')).toBeInTheDocument();
    expect(saved).toHaveLength(0);
  });
});
