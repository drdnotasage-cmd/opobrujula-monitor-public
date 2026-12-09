"""Ampliación DGFP: seguimiento acotado y persistente de nuevas páginas C1."""
import hashlib
import logging
import re
import time
import unicodedata
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit, unquote

from detector import DOCUMENT_EXTENSIONS

log = logging.getLogger('OpoBrujula')
ROOT = '/funcion-publica/dgfp/acceso-empleo-publico/convocatorias-personal-funcionario/generales'
SOURCES = ('funcion_publica', 'funcion_publica_destinos_c1')
C1 = re.compile(r'\b(?:advo|administrativ[oa]s?|adm(?:tvo|vo)?|c1)\b')
OTHER = re.compile(r'\b(?:aux|auxiliar(?:es)?|c2|gace|gestion|gsi|tai|tais|tic|tac|egoa|etgoa|informatica|promocion interna)\b')
DEST = re.compile(r'\b(?:destinos?|vacantes?|puestos?)\b')


def normalize(value):
    value = ''.join(c for c in unicodedata.normalize('NFKD', unquote(value).lower()) if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]+', ' ', value).strip()


def canonical(url):
    p = urlsplit(url)
    path = p.path.rstrip('/')
    if path.lower().endswith('.html'):
        path = path[:-5]
    if p.scheme != 'https' or p.netloc.lower() != 'digital.gob.es' or not path.startswith(ROOT + '/'):
        return None
    if path.lower().endswith(DOCUMENT_EXTENSIONS):
        return None
    return urlunsplit(('https', 'digital.gob.es', path, '', ''))


def candidate(url, title, parent_kind=None):
    url = canonical(url)
    if not url:
        return None
    path = urlsplit(url).path
    suffix = normalize(path[len(ROOT):])
    slug = normalize(path.rsplit('/', 1)[-1])
    label = slug + ' ' + normalize(title)
    if OTHER.search(suffix) or OTHER.search(label):
        return None
    if C1.search(suffix) or C1.search(label):
        return url, 'target'
    if DEST.search(label):
        # Una página de destinos genérica también puede ser la nueva publicación.
        return url, 'target'
    if re.fullmatch(r'(?:convocatorias? ?)?20\d\d(?: (?:y )?20\d\d)*', slug) or re.search(r'\b(?:convocatorias?|procesos selectivos)\b', slug):
        return url, 'index'
    if parent_kind == 'target' and path.count('/') > ROOT.count('/') + 1 and re.search(r'\b(?:oferta|anexos?|resolucion|publicaciones?)\b', label):
        return url, 'target'
    return None


def options(config):
    return config.get('discovery_administrativo', {})


def memory(state):
    mem = state.setdefault('discovery_administrativo', {})
    mem.setdefault('pages', {})
    mem.setdefault('sources', {})
    mem.setdefault('historical_targets', [])
    return mem


def fixed_urls(config):
    return {canonical(m['url']) for m in config.get('monitors', []) if m.get('enabled', True)}


def discover(config, mem, links, owner, historical, parent_kind=None):
    seen = set(owner.setdefault('seen_links', []))
    fixed = fixed_urls(config)
    historical_targets = set(mem['historical_targets'])
    for raw, title in links.items():
        result = candidate(raw, title, parent_kind)
        if not result:
            continue
        url, kind = result
        if url in seen:
            continue
        seen.add(url)
        if url in fixed or url in mem['pages']:
            continue
        if historical and kind == 'target':
            # Las páginas históricas ya enlazadas no generan avisos masivos.
            historical_targets.add(url)
            continue
        if url in historical_targets:
            continue
        mem['pages'][url] = {'kind': kind, 'historical': historical,
                             'initialized': False}
        log.info('Descubrimiento DGFP | Registrada: %s (%s)', url, kind)
    owner['seen_links'] = sorted(seen)
    mem['historical_targets'] = sorted(historical_targets)


def seed(config, state):
    """Usar el estado PREVIO a la consulta para no perder un enlace nuevo ese día."""
    if not options(config).get('enabled'):
        return
    mem = memory(state)
    for source in SOURCES:
        previous = state.get('monitors', {}).get(source, {})
        owner = mem['sources'].setdefault(source, {})
        if not owner.get('initialized') and previous.get('initialized'):
            discover(config, mem, previous.get('links', {}), owner, True)
            owner['initialized'] = True


def run(config, state, telegram, *, create_detector, scan_monitor, report_error, save_state):
    opts = options(config)
    if not opts.get('enabled'):
        return 0
    mem = memory(state)
    pages = mem['pages']
    failures = 0
    for source in SOURCES:
        current = state.get('monitors', {}).get(source, {})
        if current.get('initialized'):
            owner = mem['sources'].setdefault(source, {})
            discover(config, mem, current.get('links', {}), owner, not owner.get('initialized'))
            owner['initialized'] = True
    save_state(state)
    started = time.monotonic()
    visited = set()
    limit = max(1, min(20, int(opts.get('max_pages_per_run', 20))))
    budget = max(10, int(opts.get('soft_budget_seconds', 90)))
    while len(visited) < limit and time.monotonic() - started < budget:
        remaining = [url for url in pages if url not in visited and url not in fixed_urls(config)]
        if not remaining:
            break
        remaining.sort(key=lambda u: (pages[u].get('last_attempt', ''), u))
        url = remaining[0]
        visited.add(url)
        entry = pages[url]
        entry['last_attempt'] = datetime.now(timezone.utc).isoformat()
        monitor = {'id': 'dgfp_auto_' + hashlib.sha256(url.encode()).hexdigest()[:20],
                   'name': 'Función Pública - Administrativo AGE (descubrimiento)',
                   'url': url, 'type': 'web', 'selector': 'main',
                   'destinations': opts.get('destinations', [{'destination': 'publicaciones'}]),
                   'settings': {'notify_on_first_run': not entry.get('historical', False),
                                'request_timeout': 12, 'max_retries': 1}}
        detector = None
        try:
            detector = create_detector(config, monitor)
            if entry['kind'] == 'index':
                result = detector.scan(monitor)
                discover(config, mem, result['links'], entry,
                         entry.get('historical', False) and not entry.get('initialized'), 'index')
                # Si el índice publica directamente un archivo de destinos C1,
                # reutilizar el motor de avisos solo con los documentos pertinentes.
                docs = {u: d for u, d in result['documents'].items()
                        if C1.search(normalize(u + ' ' + d['title']))
                        and DEST.search(normalize(u + ' ' + d['title']))
                        and not OTHER.search(normalize(u + ' ' + d['title']))}
                if docs or monitor['id'] in state.get('monitors', {}):
                    monitor['settings']['detect_text_changes'] = False
                    # Reutilizar la respuesta ya descargada; no consultar dos veces.
                    result = {**result, 'documents': docs}
                    detector.scan = lambda _monitor: result
                    scan_monitor(monitor, config, state, detector, telegram)
                entry['initialized'] = True
            else:
                scan_monitor(monitor, config, state, detector, telegram)
                current = state['monitors'][monitor['id']]
                discover(config, mem, current.get('links', {}), entry, False, 'target')
                entry['initialized'] = True
            entry['errors'] = 0
            entry.pop('last_error', None)
            log.info('Descubrimiento DGFP | %s | %s', entry['kind'], url)
        except Exception as error:
            failures += 1
            entry['errors'] = entry.get('errors', 0) + 1
            entry['last_error'] = type(error).__name__
            log.error('Descubrimiento DGFP | %s | %s', url, type(error).__name__)
            report_error(monitor, config, state, telegram, error)
        finally:
            if detector is not None:
                detector.session.close()
            save_state(state)
    log.info('Descubrimiento DGFP | Páginas registradas: %s | Consultadas: %s | Errores: %s', len(pages), len(visited), failures)
    return failures
