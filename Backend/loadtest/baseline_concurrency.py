"""Measure how latency changes as concurrent requests rise, against a cheap endpoint.

WHAT THIS IS FOR, AND WHAT IT IS NOT. The full picture needs exam_start_load.py, which drives
real candidates through Aadhaar OCR and a photo upload - and that needs seeded data in the
target's own database. This needs nothing: it asks one harmless page for itself, N times at
once, and watches what happens to the response time as N grows.

It therefore measures the FLOOR, not the ceiling: how many requests the web tier can have in
flight before they start queueing behind each other. gunicorn serves roughly workers x threads
at a time (gunicorn.conf.py caps that at 3 x 2 = 6), so the shape of the curve is the finding:

  flat as N grows            there is headroom; the limit is further out than this test reaches
  rising in proportion to N  every worker is busy and requests are waiting their turn
  errors or timeouts         the limit is below N, and real candidates would see this

A request that is only served after a queue is indistinguishable, to the person waiting, from a
slow server. So if a trivial page already queues at 50, the exam start - which is far more
expensive per request - cannot possibly be fine at 50.

The endpoint defaults to /login, deliberately: it runs the full Django stack for every request
(middleware, the SPA view, the runtime config) but touches neither the database nor OCR, so what
it isolates really is the web tier. It is not rate-limited, which matters because every request
here comes from ONE address and an IP-based limit would otherwise be what got measured.
"""
import argparse
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests


def one_request(session, url, timeout):
    started = time.perf_counter()
    try:
        response = session.get(url, timeout=timeout)
        return time.perf_counter() - started, response.status_code, None
    except requests.RequestException as exc:
        return time.perf_counter() - started, None, type(exc).__name__


def burst_reusing(url, n, timeout, sessions):
    """Same burst, but over connections that are already open and already handshaked.

    This exists to separate two costs that the plain burst adds together. Fifty candidates are
    fifty machines, each paying its own TLS handshake in parallel; this load generator is ONE
    machine paying fifty handshakes through one CPU, which is not the same thing and can make a
    perfectly healthy server look saturated. If the warm numbers are much flatter than the cold
    ones, the growth was handshake cost on this side and the server has more headroom than the
    cold run suggests.
    """
    barrier = threading.Barrier(n)

    def run(i):
        barrier.wait()
        return one_request(sessions[i], url, timeout)

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(run, range(n)))


def burst(url, n, timeout):
    """n requests released together, each on its own connection.

    A fresh Session per thread on purpose: a shared one pools connections, and a pool smaller
    than n quietly serialises the requests, which would measure the pool rather than the server
    and make an overloaded server look calm.
    """
    barrier = threading.Barrier(n)
    results = []

    def run(_):
        session = requests.Session()
        barrier.wait()
        return one_request(session, url, timeout)

    with ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(run, range(n)))
    return results


def pct(values, p):
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    k = (len(ordered) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--path', default='/login')
    parser.add_argument('--levels', default='1,5,10,25,50',
                        help='Concurrency levels to try, in order.')
    parser.add_argument('--rounds', type=int, default=3,
                        help='Bursts per level; the results are pooled.')
    parser.add_argument('--timeout', type=float, default=60)
    parser.add_argument('--reuse', action='store_true',
                        help='Open and handshake every connection first, then measure. '
                             'Isolates server queueing from this load generator own TLS cost.')
    args = parser.parse_args()

    if 'prod' in args.base_url or 'accelirate-internal.com' in args.base_url:
        print('Refusing to aim this at what looks like production.', file=sys.stderr)
        return 2

    url = args.base_url.rstrip('/') + args.path
    levels = [int(x) for x in args.levels.split(',')]

    print(f'{url}\n{args.rounds} round(s) per level\n')
    # One throwaway request first: App Service may have scaled to zero or be cold, and a cold
    # start measured as if it were load would be the headline finding and the wrong one.
    print('warming up...', end=' ', flush=True)
    warm, status, err = one_request(requests.Session(), url, args.timeout)
    print(f'{warm:.2f}s (status {status}{", " + err if err else ""})\n')

    print(f'{"concurrent":>10} {"n":>5} {"p50":>8} {"p95":>8} {"max":>8} {"vs 1-at-a-time":>15}  errors')
    print('-' * 72)
    baseline = None
    for n in levels:
        samples, codes, errors = [], [], []
        sessions = None
        if args.reuse:
            # Opened and used once each, so the handshake and the pool are already paid for by
            # the time the measured burst starts.
            sessions = [requests.Session() for _ in range(n)]
            with ThreadPoolExecutor(max_workers=n) as warm_pool:
                list(warm_pool.map(lambda s: one_request(s, url, args.timeout), sessions))
        for _ in range(args.rounds):
            results = (burst_reusing(url, n, args.timeout, sessions) if args.reuse
                       else burst(url, n, args.timeout))
            for elapsed, status, err in results:
                samples.append(elapsed)
                if err:
                    errors.append(err)
                elif status >= 400:
                    codes.append(str(status))
        p50 = pct(samples, 0.50)
        if baseline is None:
            baseline = p50
        ratio = p50 / baseline if baseline else 1.0
        bad = errors + codes
        summary = f'{len(bad)}' if bad else '-'
        if bad:
            summary += f' ({", ".join(sorted(set(bad))[:3])})'
        print(f'{n:>10} {len(samples):>5} {p50:>7.2f}s {pct(samples, 0.95):>7.2f}s '
              f'{max(samples):>7.2f}s {ratio:>14.1f}x  {summary}')

    print('\nHow to read the last column: 1x means the server absorbed the extra load without')
    print('anyone waiting. Near Nx at N concurrent means requests are queueing one behind the')
    print('other, and the exam start - far more expensive per request - would be worse.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
