# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The service's request-latency histogram, scraped as Prometheus reads it, has the shared buckets."""
from industryflow_contracts.request_metrics import REQUEST_LATENCY_BUCKETS


def test_a_served_request_is_counted_in_the_shared_buckets(client):
    c, _ = client
    assert c.get("/health").status_code == 200
    text = c.get("/metrics").text
    for le in REQUEST_LATENCY_BUCKETS:
        assert f'le="{float(le)}"' in text and 'handler="/health"' in text, le
