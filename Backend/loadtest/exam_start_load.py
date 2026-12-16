"""Drive N candidates through the start of an exam at the same moment, and time each step.

WHAT THIS MEASURES, AND WHY IT IS THIS AND NOT A PAGE-LOAD TEST. Sitting an exam is light on
the server: the proctoring guards (face identity, vision, camera, display) all run in the
candidate's own browser, so a candidate reading a question costs nothing. Starting one is
heavy, and it is heavy in a way that does not scale with instance size for free:

  identity/aadhaar/   runs Aadhaar OCR synchronously inside the request (rapidocr), CPU-bound
  identity/           validates and uploads a photo to blob storage, network-bound
  exam/begin/         builds the paper - question selection across every section

and gunicorn serves roughly workers x threads requests at once, which gunicorn.conf.py caps at
3 x 2 = 6 regardless of how many cores the plan has. Fifty people clicking Start together is
therefore a queue at a door six wide, and the question is how long the queue takes to clear and
whether anything times out (gunicorn's own timeout is 120s by default).

HOW TO READ THE RESULT. p50 is the typical candidate; p95 and max are the ones who will raise a
ticket. A step whose max approaches WEB_TIMEOUT is the bottleneck, and the error counts say
whether anyone was turned away outright rather than merely kept waiting.

A barrier holds every thread until all of them are ready, so the burst is genuinely
simultaneous rather than smeared over the time it takes to start fifty threads - the smeared
version flatters the server and is the usual reason a load test says everything is fine.

    python manage.py seed_load_test --candidates 50 --out tokens.json
    python loadtest/exam_start_load.py --base-url https://host --tokens tokens.json
    python manage.py seed_load_test --cleanup

RUN IT AGAINST POSTGRES, NOT THE LOCAL SQLITE DEMO. settings_localdemo uses SQLite, which
permits one writer at a time, so concurrent candidates collide on "database is locked" at the
first write and the run measures SQLite's lock rather than the server's capacity. That failure
is not a bug in the app and will not happen on a Postgres environment. The local demo is still
useful for checking that this script itself works end to end - just not for a number.

Requires only `requests`, which is already a dependency - deliberately no async client, because
asking somebody to pip install a load-testing stack is how a load test does not get run.
"""
import argparse
import io
import json
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

# Each step is (label, callable). Timed separately so the result names the bottleneck instead
# of reporting one number for "starting an exam".
STEP_LABELS = ['landing', 'verify-email', 'identity-aadhaar', 'identity', 'begin', 'session']


def build_photo(width=900, height=560):
    """A synthetic ID-card image, generated rather than shipped.

    Never a real Aadhaar card: this repository is public, and a real card is somebody's
    identity document. The OCR will not find a number in it, which is fine and is in fact the
    honest case to measure - the cost being timed is running OCR over an image, and rapidocr
    does that work whether or not it finds anything. A card that parsed would take the SAME
    path plus a database write.

    Text rather than noise, because an image of random pixels can be rejected early by the
    decoder and would measure nothing.
    """
    from PIL import Image, ImageDraw
    image = Image.new('RGB', (width, height), (242, 244, 248))
    draw = ImageDraw.Draw(image)
    draw.rectangle([20, 20, width - 20, height - 20], outline=(40, 60, 90), width=4)
    for i, line in enumerate([
        'GOVERNMENT OF SYNTHETIC DATA', 'LOAD TEST ARTEFACT - NOT AN IDENTITY DOCUMENT',
        'Name: Load Test Candidate', 'DOB: 01/01/1990', 'XXXX XXXX 0000',
    ]):
        draw.text((48, 70 + i * 64), line, fill=(20, 30, 50))
    buffer = io.BytesIO()
    image.save(buffer, format='JPEG', quality=85)
    return buffer.getvalue()


class Candidate:
    """One virtual candidate: a session, a token, and the timings it collected."""

    def __init__(self, base_url, token, photo, timeout):
        self.base = base_url.rstrip('/')
        self.token = token
        self.photo = photo
        self.timeout = timeout
        self.session = requests.Session()
        self.timings = {}
        self.failures = []

    def _timed(self, label, method, path, **kwargs):
        url = f'{self.base}/api{path}'
        started = time.perf_counter()
        try:
            response = self.session.request(method, url, timeout=self.timeout, **kwargs)
            elapsed = time.perf_counter() - started
            self.timings[label] = elapsed
            if response.status_code >= 400:
                self.failures.append((label, str(response.status_code),
                                      response.text[:160].replace('\n', ' ')))
                return None
            return response
        except requests.RequestException as exc:
            # A timeout is recorded with its elapsed time, not dropped: a step that takes the
            # full timeout and then fails is the most important data point in the whole run,
            # and leaving it out of the percentiles makes an overloaded server look fast.
            self.timings[label] = time.perf_counter() - started
            self.failures.append((label, type(exc).__name__, str(exc)[:160]))
            return None

    def run(self):
        t = self.token
        if self._timed('landing', 'GET', f'/exam/token/{t}/') is None:
            return self
        # The address the seeder gave this candidate. Verifying it is the gate before identity.
        if self._timed('verify-email', 'POST', f'/exam/token/{t}/verify-email/',
                       json={'email': self.email}) is None:
            return self
        # The OCR step. Its failure does not stop the run: Aadhaar capture allows retries
        # (services/aadhaar.can_retry), and what is being measured is the cost of the request,
        # which the server pays whether or not the card parses.
        self._timed('identity-aadhaar', 'POST', f'/exam/token/{t}/identity/aadhaar/',
                    files={'id_photo': ('card.jpg', self.photo, 'image/jpeg')})
        # This is the step that issues the attempt token - everything after it is authenticated
        # as the attempt (CandidateAttemptAuthentication), not as the invitation.
        identified = self._timed('identity', 'POST', f'/exam/token/{t}/identity/',
                                 files={'face_photo': ('face.jpg', self.photo, 'image/jpeg')})
        if identified is None:
            return self
        try:
            attempt_token = identified.json().get('attempt_token')
        except ValueError:
            attempt_token = None
        if not attempt_token:
            self.failures.append(('identity', 'NoAttemptToken', identified.text[:160]))
            return self
        headers = {'Authorization': f'Bearer {attempt_token}'}
        if self._timed('begin', 'POST', '/exam/begin/', headers=headers) is None:
            return self
        self._timed('session', 'GET', '/exam/session/', headers=headers)
        return self


def percentiles(values):
    if not values:
        return {}
    ordered = sorted(values)
    def pct(p):
        if len(ordered) == 1:
            return ordered[0]
        k = (len(ordered) - 1) * p
        lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
        return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)
    return {'n': len(ordered), 'p50': pct(0.50), 'p95': pct(0.95), 'p99': pct(0.99),
            'max': ordered[-1], 'mean': statistics.fmean(ordered)}


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--base-url', required=True,
                        help='e.g. https://app-aptitude-stg-eastus.azurewebsites.net')
    parser.add_argument('--tokens', required=True, help='tokens.json from seed_load_test')
    parser.add_argument('--concurrency', type=int, default=0,
                        help='How many start at once (default: all of them).')
    parser.add_argument('--timeout', type=float, default=130,
                        help="Per-request timeout. Default 130s, just over gunicorn's 120s, so "
                             'a server-side timeout is seen as one rather than hidden by ours.')
    args = parser.parse_args()

    if 'prod' in args.base_url or 'accelirate-internal.com' in args.base_url:
        print('Refusing to point a load test at what looks like production.\n'
              'Run it against staging. If this really is a non-production host, rename it or '
              'edit this check deliberately.', file=sys.stderr)
        return 2

    with open(args.tokens, encoding='utf-8') as handle:
        payload = json.load(handle)
    tokens = payload['tokens']
    concurrency = args.concurrency or len(tokens)
    tokens = tokens[:concurrency]

    print(f'Building a synthetic ID image...')
    photo = build_photo()
    print(f'{len(photo) / 1024:.0f} KB. Starting {len(tokens)} candidates at once against '
          f'{args.base_url}\n')

    barrier = threading.Barrier(len(tokens))
    candidates = []
    for i, token in enumerate(tokens):
        c = Candidate(args.base_url, token, photo, args.timeout)
        c.email = payload.get('emails', {}).get(token)
        if not c.email:
            print(f'tokens file has no email for a token - re-run seed_load_test to regenerate '
                  f'it (the driver needs the address to pass verify-email).', file=sys.stderr)
            return 2
        candidates.append(c)

    def run_one(c):
        barrier.wait()          # everybody waits here, then all go together
        return c.run()

    wall_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(tokens)) as pool:
        list(pool.map(run_one, candidates))
    wall = time.perf_counter() - wall_start

    print(f'{"step":<18} {"n":>4} {"p50":>8} {"p95":>8} {"p99":>8} {"max":>8}')
    print('-' * 60)
    for label in STEP_LABELS:
        stats = percentiles([c.timings[label] for c in candidates if label in c.timings])
        if not stats:
            print(f'{label:<18}    -  (never reached)')
            continue
        print(f'{label:<18} {stats["n"]:>4} {stats["p50"]:>7.2f}s {stats["p95"]:>7.2f}s '
              f'{stats["p99"]:>7.2f}s {stats["max"]:>7.2f}s')

    failures = [f for c in candidates for f in c.failures]
    print(f'\nwall clock for the whole burst: {wall:.1f}s')
    print(f'candidates that reached the paper: '
          f'{sum(1 for c in candidates if "session" in c.timings and not c.failures)}'
          f'/{len(candidates)}')
    if failures:
        print(f'\n{len(failures)} failure(s):')
        counts = {}
        for label, kind, detail in failures:
            counts.setdefault((label, kind), [0, detail])
            counts[(label, kind)][0] += 1
        for (label, kind), (n, detail) in sorted(counts.items(), key=lambda kv: -kv[1][0]):
            print(f'  {n:>4}x {label} -> {kind}: {detail}')
    else:
        print('\nno failures')
    return 0


if __name__ == '__main__':
    sys.exit(main())
