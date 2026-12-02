"""Bounded order reads using Upbit's current query-string API.

Order submission remains the existing SDK implementation. This adapter never
retries POSTs and never prints signed URLs, API responses or credentials.
"""
import json
import urllib.error
import urllib.parse
import urllib.request
import pyupbit


class UpbitClient(pyupbit.Upbit):
    def _order_get(self, path, params):
        query = urllib.parse.urlencode(params, doseq=True)
        request = urllib.request.Request(
            'https://api.upbit.com' + path + '?' + query,
            headers=self._request_headers(params), method='GET')
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                return json.loads(response.read(2_000_000))
        except urllib.error.HTTPError as error:
            # Preserve a safe status without leaking a signed request or server body.
            return {'error': {'name': 'order_lookup_failed', 'httpStatus': error.code}}
        except (OSError, ValueError) as error:
            raise OSError('Upbit order lookup unavailable') from None

    def get_order(self, ticker_or_uuid, state=None, page=1, limit=100, **kwargs):
        if state is None:
            return self._order_get('/v1/order', {'uuid': ticker_or_uuid})
        if state not in {'wait', 'watch', 'done', 'cancel'}:
            raise ValueError('Unsupported order state')
        params = {'market': ticker_or_uuid, 'page': page, 'limit': min(limit, 100)}
        if state in {'wait', 'watch'}:
            # Both ordinary and conditional orders must be checked before recovery.
            params['states[]'] = ['wait', 'watch']
            path = '/v1/orders/open'
        else:
            params['state'] = state
            path = '/v1/orders/closed'
        return self._order_get(path, params)
