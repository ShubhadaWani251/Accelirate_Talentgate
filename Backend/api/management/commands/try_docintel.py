r"""Compare OCR engines on real Aadhaar cards, and report what OUR parser makes of each.

This exists because a green test suite proves our mocks agree with our code, not that either
agrees with a real card. It runs the same images through every candidate engine and scores them
on the only question that matters: would this capture have verified, or would it have dropped
the candidate into manual review?

    python manage.py try_docintel <folder-of-cards>           compare everything
    python manage.py try_docintel <image> --repeat 3          latency spread on one card
    python manage.py try_docintel <image> --shipped           exercise the production code path

PRIVACY. These are real identity documents. The command never prints a full Aadhaar number - any
long digit run is masked to its last four, the same thing we persist - and never writes the OCR
text to disk. The images themselves ARE sent to Azure, which is the thing being tested, so use
cards whose owners are content with that: your own, or a colleague's with their agreement. Not a
candidate's.
"""

import base64
import glob
import os
import time

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

API_VERSION = '2024-11-30'
DEFAULT_MODELS = ('prebuilt-read', 'prebuilt-idDocument')
LOCAL = 'local (RapidOCR)'
POLL_INTERVAL_SECONDS = 0.4
POLL_DEADLINE_SECONDS = 30
IMAGE_SUFFIXES = ('*.jpg', '*.jpeg', '*.png', '*.bmp', '*.tif', '*.tiff')
# Azure list prices per 1,000 pages, S0, confirmed against the retail price API for Central India.
PRICE_PER_1K = {'prebuilt-read': 1.50, 'prebuilt-idDocument': 10.00, LOCAL: 0.0}


class Command(BaseCommand):
    help = 'Compare OCR engines on identity photos and report what our Aadhaar parser extracts.'

    def add_arguments(self, parser):
        parser.add_argument('image', nargs='+', help='Image file(s), or a folder of them.')
        parser.add_argument('--endpoint', default=None, help='Defaults to the configured setting.')
        parser.add_argument('--key', default=None, help='Defaults to the setting. Never printed.')
        parser.add_argument('--model', action='append', default=None,
                            help='Repeatable. Defaults to prebuilt-read and prebuilt-idDocument.')
        parser.add_argument('--repeat', type=int, default=1,
                            help='Call each model N times, for latency spread over one sample.')
        parser.add_argument('--skip-local', action='store_true',
                            help='Skip the in-process RapidOCR baseline. It is slow, but it is '
                                 'what production uses today, so it is the bar to beat.')
        parser.add_argument('--shipped', action='store_true',
                            help='Also run the REAL api.services.aadhaar path rather than this '
                                 'command\'s own copy of the protocol. Uses the configured '
                                 'settings, so it ignores --endpoint and --key.')

    def handle(self, *args, **options):
        # Falls through to settings rather than reading os.environ directly, so this exercises the
        # SAME configuration the app will use - a .env file, an App Service setting or a shell
        # variable all arrive by the route the request path takes. A command that read the
        # environment on its own could pass against config the app never sees.
        endpoint = (options['endpoint'] or settings.AZURE_DOCINTEL_ENDPOINT or '').rstrip('/')
        key = options['key'] or settings.AZURE_DOCINTEL_KEY or ''
        if not endpoint:
            raise CommandError('No endpoint. Set AZURE_DOCINTEL_ENDPOINT or pass --endpoint.')
        if not key:
            raise CommandError('No key. Set AZURE_DOCINTEL_KEY or pass --key.')

        paths = self._collect_images(options['image'])
        if not paths:
            raise CommandError('No images found.')
        if not self._preflight(endpoint, key):
            return

        models = options['model'] or list(DEFAULT_MODELS)
        results = []
        for path in paths:
            try:
                image_bytes = open(path, 'rb').read()
            except OSError as exc:
                self.stdout.write(self.style.ERROR(f'cannot read {path}: {exc}'))
                continue
            self.stdout.write(self.style.MIGRATE_HEADING(
                f'\n{os.path.basename(path)}  ({len(image_bytes) / 1024:.0f} KB)'))
            for model in models:
                for run in range(options['repeat']):
                    results.append(
                        self._try(endpoint, key, model, image_bytes, run, options['repeat']))
            if not options['skip_local']:
                results.append(self._try_local(image_bytes))
            if options['shipped']:
                self._try_shipped(image_bytes)

        self._summarise([r for r in results if r], len(paths))

    @staticmethod
    def _collect_images(args):
        """Expand folders into the images inside them; leave explicit files alone."""
        paths = []
        for arg in args:
            if os.path.isdir(arg):
                for suffix in IMAGE_SUFFIXES:
                    paths.extend(sorted(glob.glob(os.path.join(arg, suffix))))
            else:
                paths.append(arg)
        return paths

    # ---------------------------------------------------------------- engines

    def _try(self, endpoint, key, model, image_bytes, run, total_runs):
        label = model if total_runs == 1 else f'{model} (run {run + 1}/{total_runs})'
        self.stdout.write(self.style.HTTP_INFO(f'\n  {label}'))
        started = time.monotonic()
        try:
            payload, submit_s, polls = self._analyze(endpoint, key, model, image_bytes)
        except Exception as exc:
            self.stdout.write(self.style.ERROR(
                f'    FAILED after {time.monotonic() - started:.2f}s: {exc}'))
            return None
        elapsed = time.monotonic() - started

        self.stdout.write(
            (self.style.SUCCESS if elapsed < 5 else self.style.WARNING)(
                f'    {elapsed:.2f}s  (submit {submit_s:.2f}s, then {polls} poll'
                f'{"" if polls == 1 else "s"})'))

        analyze = payload.get('analyzeResult', {})
        text = analyze.get('content') or ''
        self.stdout.write(f'    {len(text)} chars of text')
        for doc in analyze.get('documents') or []:
            self.stdout.write(f'    docType {doc.get("docType")} '
                              f'(confidence {doc.get("confidence")})')
            for name, field in sorted((doc.get('fields') or {}).items()):
                field = field or {}
                value = (field.get('valueString') or field.get('valueDate')
                         or field.get('valueCountryRegion') or field.get('content') or '')
                self.stdout.write(f'      {name:<18} {self._redact(str(value)):<22}'
                                  f'conf {field.get("confidence")}')
        return self._run_our_parser(text, model, elapsed)

    def _try_local(self, image_bytes):
        """The incumbent. Whatever Azure does has to beat THIS to be worth paying for."""
        from api.services import aadhaar

        self.stdout.write(self.style.HTTP_INFO(f'\n  {LOCAL}'))
        started = time.monotonic()
        try:
            text = aadhaar._local_ocr_text(image_bytes)
        except Exception as exc:
            self.stdout.write(self.style.ERROR(f'    FAILED: {exc}'))
            return None
        elapsed = time.monotonic() - started
        self.stdout.write(f'    {elapsed:.2f}s, {len(text)} chars of text')
        return self._run_our_parser(text, LOCAL, elapsed)

    def _try_shipped(self, image_bytes):
        """Exercise the production code path, not this command's own copy of the protocol.

        Everything above proves the SERVICE works and that this file speaks to it correctly.
        Neither is the thing we deploy: api.services.aadhaar._docintel_text implements the same
        submit-and-poll sequence separately, and a mistake in it would pass every test in
        test_aadhaar_docintel.py, because those tests mock the HTTP and so agree with whatever
        shape the code under test expects. This is the only check that catches a production
        client whose assumptions and Azure's actual responses have drifted apart.
        """
        from api.services import aadhaar

        self.stdout.write(self.style.HTTP_INFO('\n  shipped path - api.services.aadhaar'))
        if not aadhaar._docintel_configured():
            self.stdout.write(self.style.WARNING(
                '    skipped: AZURE_DOCINTEL_ENDPOINT/KEY are not in the settings this process\n'
                '    loaded. --endpoint and --key do not reach it; set the environment instead.'))
            return
        self.stdout.write(f'    model {aadhaar._DOCINTEL_MODEL}')
        started = time.monotonic()
        text = aadhaar._docintel_text(image_bytes)
        elapsed = time.monotonic() - started
        if text is None:
            self.stdout.write(self.style.ERROR(
                f'    returned None after {elapsed:.2f}s - it gave up and fell back to the local\n'
                '    engine. The reason was logged as a warning by api.services.aadhaar.'))
            return
        self.stdout.write(self.style.SUCCESS(f'    {elapsed:.2f}s, {len(text)} chars'))
        self._run_our_parser(text, 'shipped', elapsed)

    # ---------------------------------------------------------------- scoring

    def _run_our_parser(self, text, engine, elapsed):
        """What would OUR pipeline conclude? The only question that decides the candidate."""
        from api.services.aadhaar import (_extract_dob, _extract_masked_last4,
                                          _extract_verhoeff_valid_number,
                                          _looks_like_aadhaar_card)

        markers = _looks_like_aadhaar_card(text)
        number = _extract_verhoeff_valid_number(text)
        dob = _extract_dob(text)
        masked = None if number else _extract_masked_last4(text)
        verified = bool(markers and (number or masked))

        self.stdout.write('    our parser:')
        self.stdout.write(f'      card markers   {"yes" if markers else "NO"}')
        if number:
            self.stdout.write(self.style.SUCCESS(f'      number         valid, ends {number[-4:]}'))
        elif masked:
            self.stdout.write(f'      number         masked card, last4 {masked}')
        else:
            self.stdout.write(self.style.ERROR('      number         NONE'))
        self.stdout.write(f'      DOB            {dob or "not found"}')
        self.stdout.write((self.style.SUCCESS if verified else self.style.WARNING)(
            f'      -> {"WOULD VERIFY" if verified else "manual review"}'))

        return {'engine': engine, 'seconds': elapsed, 'markers': markers,
                'number': bool(number), 'masked': bool(masked), 'dob': dob is not None,
                'verified': verified}

    def _summarise(self, results, image_count):
        """The decision table. One row per engine, across every card."""
        if not results or image_count < 1:
            return
        engines = []
        for r in results:
            if r['engine'] not in engines:
                engines.append(r['engine'])

        self.stdout.write(self.style.MIGRATE_HEADING(
            f'\n\nSummary over {image_count} image{"" if image_count == 1 else "s"}'))
        self.stdout.write(f'  {"engine":<22}{"verified":>10}{"markers":>9}{"number":>8}'
                          f'{"DOB":>6}{"avg":>8}{"cost/1k":>9}')
        best = max((sum(r['verified'] for r in results if r['engine'] == e) for e in engines),
                   default=0)
        for engine in engines:
            rows = [r for r in results if r['engine'] == engine]
            n = len(rows)
            verified = sum(r['verified'] for r in rows)
            markers = sum(r['markers'] for r in rows)
            numbers = sum(r['number'] or r['masked'] for r in rows)
            dobs = sum(r['dob'] for r in rows)
            average = sum(r['seconds'] for r in rows) / n
            price = PRICE_PER_1K.get(engine, 0)
            cost = 'free' if not price else f'${price:.2f}'
            line = (f'  {engine:<22}'
                    f'{f"{verified}/{n}":>10}'
                    f'{f"{markers}/{n}":>9}'
                    f'{f"{numbers}/{n}":>8}'
                    f'{f"{dobs}/{n}":>6}'
                    f'{average:>7.2f}s'
                    f'{cost:>9}')
            self.stdout.write(self.style.SUCCESS(line) if verified == best and best else line)
        self.stdout.write(
            '\n  "verified" is the column that decides. An engine that reads the card but loses\n'
            '  the markers, or the checksum, sends the candidate to manual review regardless.')

    # ---------------------------------------------------------------- transport

    def _analyze(self, endpoint, key, model, image_bytes):
        """POST, then poll Operation-Location. Returns (payload, submit_seconds, poll_count)."""
        headers = {'Ocp-Apim-Subscription-Key': key, 'Content-Type': 'application/json'}
        url = (f'{endpoint}/documentintelligence/documentModels/'
               f'{model}:analyze?api-version={API_VERSION}')

        t0 = time.monotonic()
        response = requests.post(
            url, json={'base64Source': base64.b64encode(image_bytes).decode('ascii')},
            headers=headers, timeout=30)
        submit_s = time.monotonic() - t0
        if response.status_code != 202:
            raise RuntimeError(f'expected 202, got {response.status_code}: {response.text[:300]}')
        operation_url = response.headers.get('Operation-Location')
        if not operation_url:
            raise RuntimeError('202 but no Operation-Location header')

        polls = 0
        status = None
        deadline = time.monotonic() + POLL_DEADLINE_SECONDS
        while time.monotonic() < deadline:
            time.sleep(POLL_INTERVAL_SECONDS)
            polls += 1
            poll = requests.get(operation_url,
                                headers={'Ocp-Apim-Subscription-Key': key}, timeout=30)
            if poll.status_code != 200:
                raise RuntimeError(f'poll returned {poll.status_code}: {poll.text[:300]}')
            payload = poll.json()
            status = payload.get('status')
            if status == 'succeeded':
                return payload, submit_s, polls
            if status == 'failed':
                raise RuntimeError(f'analysis failed: {payload.get("error")}')
        raise RuntimeError(f'still {status!r} after {POLL_DEADLINE_SECONDS}s and {polls} polls')

    def _preflight(self, endpoint, key):
        """Check the credential before spending calls on images.

        Listing the models is the cheapest authenticated call there is, and it separates the two
        things a 401 on :analyze conflates - a bad credential from a bad request. The key's VALUE
        is never printed on any path through here: this scrolls into shell history.
        """
        self.stdout.write(f'endpoint: {endpoint}')
        url = f'{endpoint}/documentintelligence/documentModels?api-version={API_VERSION}'
        try:
            response = requests.get(url, headers={'Ocp-Apim-Subscription-Key': key}, timeout=30)
        except Exception as exc:
            self.stdout.write(self.style.ERROR(f'cannot reach the endpoint at all: {exc}'))
            return False

        if response.status_code == 200:
            listed = [m.get('modelId') for m in (response.json().get('value') or [])]
            prebuilt = sorted(n for n in listed if n and n.startswith('prebuilt-'))
            self.stdout.write(self.style.SUCCESS(
                f'key accepted - {len(prebuilt)} prebuilt models on this resource'))
            return True

        if response.status_code == 401:
            self._explain_401(key)
            return False

        self.stdout.write(self.style.ERROR(
            f'unexpected {response.status_code} listing models: {response.text[:300]}'))
        return False

    def _explain_401(self, key):
        """Describe what is wrong with the credential without revealing it."""
        import re

        self.stdout.write(self.style.ERROR('\n401 - the resource rejected this key.'))
        self.stdout.write('  the key (value deliberately not printed):')
        self.stdout.write(f'    length             {len(key)}   '
                          f'(Azure keys are normally 32 or 84 characters)')
        stripped = key.strip()
        if stripped != key:
            self.stdout.write(self.style.WARNING(
                f'    surrounding space  YES, {len(key) - len(stripped)} character(s) '
                '- a newline picked up by the paste is the usual culprit'))
        else:
            self.stdout.write('    surrounding space  none')
        if re.fullmatch(r'[0-9a-fA-F]+', key):
            shape = 'hex - looks like an Azure key'
        elif re.fullmatch(r'[0-9A-Za-z+/=_-]+', key):
            shape = 'alphanumeric - plausible'
        else:
            shape = 'contains characters an Azure key would not - probably mis-pasted'
        self.stdout.write(f'    character shape    {shape}')
        self.stdout.write(
            '\n  most likely causes, in the order worth checking:\n'
            '    1. the key belongs to a DIFFERENT resource - the Azure AI Vision one, say,\n'
            '       rather than accelieval-docintelligence-in\n'
            '    2. only part of the key was copied\n'
            '    3. $env:AZURE_DOCINTEL_KEY was set in a different terminal to this one\n'
            '\n  re-copy KEY 1 from the resource\'s "Keys and Endpoint" blade and set it again.')

    @staticmethod
    def _redact(value):
        """Show at most the last four digits of any long digit run. Real cards go through here."""
        import re
        return re.sub(r'\d[\d\s]{7,}',
                      lambda m: '*' * 8 + re.sub(r'\D', '', m.group())[-4:], value)
