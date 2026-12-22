#!/usr/bin/env python3
"""Basalto · raccolta dei podcast (v1.79).

Gira su GitHub Actions (.github/workflows/podcast.yml) ogni due ore, solo con la libreria standard di Python.
Legge .github/podcast/catalogo.json e la classifica di Apple Podcasts Italia, scarica i feed pubblici dei podcast
e scrive nella cartella podcast/ del sito:
  elenco.json   tutti i podcast (catalogo e classifica), ciascuno con l'ultimo episodio
  s/<id>.json   gli ultimi 100 episodi di ogni podcast
  stato.json    l'esito di ogni feed, per controllo
L'app legge solo questi file, dallo stesso indirizzo del sito: il telefono non contatta né Apple né i feed.
Sicurezza: nessun segreto e nessun dato personale (legge solo pagine pubbliche); testi ripuliti in testo semplice
(niente HTML), indirizzi solo https, risposte limitate a 30 MB, nessun file scritto fuori da podcast/.
Le puntate di prova dei podcast per abbonati (brevi, con l'invito ad abbonarsi) vengono tolte.
"""
import concurrent.futures as cf
import datetime as dt
import email.utils
import hashlib
import html
import http.cookiejar
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib

try:
    from zoneinfo import ZoneInfo
    ROMA = ZoneInfo('Europe/Rome')
except Exception:  # pragma: no cover
    ROMA = dt.timezone(dt.timedelta(hours=1))

CATALOGO = os.path.join('.github', 'podcast', 'catalogo.json')
OUT = 'podcast'
UA = 'Basalto-podcast/1.0 (+https://testext82.github.io/player-musica/)'
UA_RAI = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1'
MAX_BYTES = 30 * 1024 * 1024
TIMEOUT = 30
MAX_EPS = 100
TOP_N = 100                 # se Apple non dà i primi 100, i primi 50
TIENI_GIORNI = 60          # usciti dalla classifica: li aggiorno ancora per 60 giorni (se li segui non spariscono subito)
NS_IT = '{http://www.itunes.com/dtds/podcast-1.0.dtd}'
NS_CONTENT = '{http://purl.org/rss/1.0/modules/content/}'
ID_OK = re.compile(r'^[a-z0-9]{1,40}$')
DA_CLASSIFICA = re.compile(r'^a\d+$')     # podcast arrivati dalla classifica (a + numero Apple); quelli del catalogo hanno un nome
VERSIONE = 3                # cambia quando cambia il modo di leggere i feed: al giro dopo li rilegge tutti per intero


def log(*a):
    print(*a, flush=True)


# ---------------- rete ----------------
class SoloHttp(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme not in ('http', 'https'):
            raise urllib.error.HTTPError(newurl, code, 'redirect verso un indirizzo non web', headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(SoloHttp())
RAI_OPENER = urllib.request.build_opener(SoloHttp(), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def gunzip(data):
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(data, MAX_BYTES + 1)
    if len(out) > MAX_BYTES or d.unconsumed_tail:
        raise ValueError('risposta troppo grande')
    return out


def get(url, etag=None, lm=None, accept='*/*', opener=None, ua=None, tries=2):
    """(stato, dati, intestazioni). Con 304 i dati sono None."""
    if urllib.parse.urlsplit(url).scheme not in ('http', 'https'):
        raise ValueError('indirizzo non web')
    hd = {'User-Agent': ua or UA, 'Accept': accept, 'Accept-Encoding': 'gzip', 'Accept-Language': 'it-IT,it;q=0.9'}
    if etag:
        hd['If-None-Match'] = etag
    if lm:
        hd['If-Modified-Since'] = lm
    last = None
    for i in range(tries):
        try:
            with (opener or OPENER).open(urllib.request.Request(url, headers=hd), timeout=TIMEOUT) as r:
                data = r.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise ValueError('risposta troppo grande')
                if (r.headers.get('Content-Encoding') or '').lower() == 'gzip':
                    data = gunzip(data)
                return r.status, data, r.headers
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return 304, None, e.headers
            last = e
            if e.code < 500 and e.code != 429:
                break
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = e
        time.sleep(2 + 3 * i)
    raise last


def get_json(url, **kw):
    st, data, _ = get(url, accept='application/json', **kw)
    return json.loads(data.decode('utf-8', 'replace'))


# ---------------- pulizia ----------------
TAG = re.compile(r'<[^>]*>')
BREAK = re.compile(r'(?i)<\s*(?:br|/p|/div|/li|/h[1-6]|p|li)\b[^>]*>')


def testo(s, n):
    if not s:
        return ''
    s = BREAK.sub('\n', s)
    s = TAG.sub(' ', s)
    s = html.unescape(s).replace('\xa0', ' ')
    s = ''.join(ch for ch in s if ch == '\n' or (ord(ch) >= 32 and ch not in '\u2028\u2029\ufeff'))
    s = re.sub(r'[ \t]+', ' ', s)
    s = re.sub(r' *\n[ \n]*', '\n', s).strip()
    if len(s) > n:
        s = s[:n].rsplit(' ', 1)[0].rstrip(' ,;:.') + '…'
    return s


def riga(s, n):
    return testo(s, n).replace('\n', ' ')


def https(u):
    u = (u or '').strip()
    if u.startswith('//'):
        u = 'https:' + u
    if u.lower().startswith('http://'):
        u = 'https://' + u[7:]
    if not u.lower().startswith('https://') or len(u) > 2000 or re.search(r'[\s"\'<>\\`]', u):
        return ''
    return u


def durata(s):
    s = (s or '').strip()
    if not s:
        return 0
    try:
        if ':' in s:
            v = 0.0
            for x in s.split(':'):
                v = v * 60 + float(x or 0)
            return int(v)
        return int(float(s))
    except ValueError:
        return 0


def quando(s):
    s = (s or '').strip()
    if not s:
        return 0
    d = None
    try:
        d = email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        d = None
    if d is None:
        try:
            d = dt.datetime.fromisoformat(s.replace('Z', '+00:00'))
        except ValueError:
            return 0
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return int(d.timestamp())


def chiave(s):
    return hashlib.sha1((s or '').encode('utf-8', 'replace')).hexdigest()[:10]


# Puntata di prova di un podcast per abbonati: breve e con l'invito ad abbonarsi PER ASCOLTARE il resto
# («Il link per abbonarti al Post e ascoltare la puntata per intero», «Se vuoi ascoltare Altre Indagini, abbonati al Post»).
# Il semplice «abbonati per sostenerci» in fondo alle puntate gratuite (Internazionale, Sole 24 Ore) non conta.
PROVA = re.compile(r"(?i)(per intero|versione (?:integrale|completa)|puntata completa|continua(?:re)? (?:ad|a) ascolt"
                   r"|riservat[aoie] (?:a|agli|alle|ai) (?:persone )?abbonat|solo per (?:gli |le |i |chi |le persone )?abbonat"
                   r"|vuoi ascoltar\w*[^.]{0,80}abbona|per ascoltar\w*[^.]{0,60}abbona|abbona\w*[^.]{0,60}per ascoltar)")


ABBONA = re.compile(r'(?i)abbona')


def anteprima(desc, dur):
    return 0 < dur < 900 and bool(PROVA.search(desc or '')) and bool(ABBONA.search(desc or ''))


def norm(s):
    s = unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9]+', ' ', s).strip()


# ---------------- lettori di feed ----------------
def leggi_rss(data):
    root = ET.fromstring(data)
    ch = root.find('channel')
    if ch is None:
        raise ValueError('non è un feed RSS')

    def t(el, tag):
        x = el.find(tag)
        return (x.text or '') if x is not None and x.text else ''

    img = ''
    x = ch.find(NS_IT + 'image')
    if x is not None:
        img = x.get('href') or ''
    if not img:
        img = t(ch, 'image/url')
    show = {'t': riga(t(ch, 'title'), 200), 'a': riga(t(ch, NS_IT + 'author'), 120),
            'desc': testo(t(ch, 'description') or t(ch, NS_IT + 'summary'), 1200), 'img': https(img), 'link': https(t(ch, 'link'))}
    eps, prove = [], []
    for it in ch.findall('item'):
        enc = it.find('enclosure')
        if enc is None:
            continue
        url, typ = enc.get('url') or '', (enc.get('type') or '').lower()
        audio = typ.startswith('audio/') or bool(re.search(r'\.(mp3|m4a|aac)(\?|$)', url, re.I))
        video = typ in ('video/mp4', 'video/x-m4v', 'video/quicktime') or bool(re.search(r'\.(mp4|m4v)(\?|$)', url, re.I))
        u = https(url)
        if not u or not (audio or video):
            continue
        d = t(it, NS_CONTENT + 'encoded') or t(it, 'description') or t(it, NS_IT + 'summary')
        ep = {'k': chiave(t(it, 'guid') or url), 't': riga(t(it, 'title') or t(it, NS_IT + 'title'), 300), 'd': quando(t(it, 'pubDate')),
              'dur': durata(t(it, NS_IT + 'duration')), 'u': u, 'desc': testo(d, 700)}
        if video and not audio:
            ep['v'] = 1
        if anteprima(ep['desc'], ep['dur']):
            prove.append(f"{ep['t'][:80]} · {ep['dur']} s · {ep['desc'][:160]}")
            continue
        eps.append(ep)
    return show, eps, prove


def leggi_rai(slug):
    if not re.fullmatch(r'[a-z0-9-]{1,80}', slug):
        raise ValueError('nome del programma non valido')
    base = 'https://www.raiplaysound.it/programmi/' + slug
    try:
        get('https://www.raiplaysound.it/', opener=RAI_OPENER, ua=UA_RAI, tries=1)     # cookie di sessione, come il sito
    except Exception:
        pass
    _, data, _ = get(base + '.json', accept='application/json', opener=RAI_OPENER, ua=UA_RAI)
    j = json.loads(data.decode('utf-8', 'replace'))
    pi = j.get('podcast_info') or {}
    show = {'t': riga(j.get('title') or '', 200), 'a': 'RaiPlay Sound', 'desc': testo(pi.get('description') or '', 1200),
            'img': https(urllib.parse.urljoin(base, pi.get('image') or '')), 'link': base,
            'altro': [f"{(t.get('label') or t.get('title') or '')[:60]} → {t.get('weblink', '')}" for t in (j.get('tab_menu') or []) if t.get('content_type') == 'playlist'][:12]}
    eps = []
    for c in ((j.get('block') or {}).get('cards') or []):
        au = c.get('downloadable_audio') or {}
        url = au.get('url') or (c.get('audio') or {}).get('url') or ''
        u = https(urllib.parse.urljoin(base, url)) if url else ''
        if not u:
            continue
        d = 0
        try:
            d = int(dt.datetime.strptime(f"{c.get('create_date', '')} {c.get('create_time', '') or '00:00'}".strip(), '%d-%m-%Y %H:%M').replace(tzinfo=ROMA).timestamp())
        except ValueError:
            pass
        eps.append({'k': chiave(c.get('uniquename') or url), 't': riga(c.get('toptitle') or c.get('title') or '', 300), 'd': d,
                    'dur': durata((c.get('audio') or {}).get('duration') or ''), 'u': u, 'desc': testo(c.get('description') or '', 700)})
    return show, eps, []


# ---------------- Apple ----------------
def itunes_cerca(term, autore=False):
    p = {'term': term, 'country': 'IT', 'media': 'podcast', 'entity': 'podcast', 'limit': 200 if autore else 15}
    if autore:
        p['attribute'] = 'authorTerm'                    # tutti i podcast di un editore
    q = urllib.parse.urlencode(p)
    return get_json('https://itunes.apple.com/search?' + q).get('results') or []


def itunes_info(ids):
    out = {}
    ids = [i for i in dict.fromkeys(ids) if i.isdigit()]
    for k in range(0, len(ids), 100):
        q = urllib.parse.urlencode({'id': ','.join(ids[k:k + 100]), 'country': 'IT', 'entity': 'podcast'})
        for r in get_json('https://itunes.apple.com/lookup?' + q).get('results') or []:
            if r.get('collectionId'):
                out[str(r['collectionId'])] = r
        time.sleep(1)
    return out


def classifica():
    err = None
    for n in dict.fromkeys((TOP_N, 50)):
        for url in ('https://rss.marketingtools.apple.com/api/v2/it/podcasts/top/%d/podcasts.json' % n,
                    'https://rss.applemarketingtools.com/api/v2/it/podcasts/top/%d/podcasts.json' % n):
            try:
                res = get_json(url)['feed']['results']
                ids = [str(x['id']) for x in res if str(x.get('id', '')).isdigit()]
                if ids:
                    return ids
            except Exception as e:
                err = e
    try:
        j = get_json('https://itunes.apple.com/it/rss/toppodcasts/limit=%d/json' % TOP_N)
        return [e['id']['attributes']['im:id'] for e in j['feed']['entry']]
    except Exception as e:
        raise RuntimeError(f'classifica non disponibile ({err}; {e})')


def scegli(p, results):
    nome, aut = norm(p.get('trova') or p['nome']), norm(p.get('autore', ''))
    cand = []
    for r in results:
        if not r.get('feedUrl'):
            continue
        cn, an = norm(r.get('collectionName', '')), norm(r.get('artistName', ''))
        if cn == nome:
            sc = 3
        elif nome and (cn.startswith(nome) or nome in cn):
            sc = 2
        elif nome and set(nome.split()) <= set(cn.split()):
            sc = 1
        else:
            continue
        if aut:
            sc += 2 if (aut in an or aut in cn) else -1
        cand.append((sc, r.get('releaseDate', ''), r))
    cand.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return cand


# ---------------- file ----------------
def leggi(path, vuoto):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return vuoto


def scrivi(path, obj, leggibile=False):
    """Scrive solo se il contenuto cambia (così non nasce un commit a ogni giro)."""
    txt = json.dumps(obj, ensure_ascii=False, indent=1 if leggibile else None, separators=None if leggibile else (',', ':')) + '\n'
    try:
        with open(path, encoding='utf-8') as f:
            if f.read() == txt:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(txt)
    os.replace(tmp, path)
    return True


def oggi():
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d')


def main():
    cat = leggi(CATALOGO, None)
    if not cat:
        log('catalogo mancante o illeggibile'); return 1
    vecchio = leggi(os.path.join(OUT, 'stato.json'), {})
    vfeeds = vecchio.get('feeds') or {}
    velenco = leggi(os.path.join(OUT, 'elenco.json'), {})
    stato = {'versione': VERSIONE, 'feeds': {}, 'ricerca': {}, 'classifica': ''}
    rileggi = vecchio.get('versione') != VERSIONE
    lavori = {}                      # id → {fonte, apple, rai, feed, cat, top}

    # 1) catalogo
    for p in cat['podcast']:
        pid = p['id']
        if not ID_OK.match(pid):
            log('id non valido', pid); continue
        w = {'cat': p.get('cat'), 'nome': p.get('nome', ''), 'top': None}
        if p.get('rai'):
            w['rai'] = p['rai']
        elif p.get('feed'):
            w['feed'] = https(p['feed'])
        elif p.get('apple'):
            w['apple'] = str(p['apple'])
        elif p.get('cerca'):
            prev = (vfeeds.get(pid) or {}).get('apple')
            if prev and (vfeeds.get(pid) or {}).get('cercato') == p['cerca']:
                w['apple'] = prev                       # già trovato a un giro precedente
                if (vecchio.get('ricerca') or {}).get(pid):
                    stato['ricerca'][pid] = vecchio['ricerca'][pid]
            else:
                try:
                    res = itunes_cerca(p['cerca'])
                    cand = scegli(p, res)
                    stato['ricerca'][pid] = [[str(r['collectionId']), r.get('collectionName'), r.get('artistName'), (r.get('releaseDate') or '')[:10], sc] for sc, _, r in cand[:5]] \
                        or [[str(r.get('collectionId')), r.get('collectionName'), r.get('artistName'), (r.get('releaseDate') or '')[:10], 'non scelto'] for r in res[:8]]
                    if cand and cand[0][0] >= 3:
                        w['apple'] = str(cand[0][2]['collectionId'])
                except Exception as e:
                    stato['ricerca'][pid] = f'errore: {e}'
                time.sleep(3.5)                          # Apple accetta circa 20 ricerche al minuto
            w['cercato'] = p['cerca']
        lavori[pid] = w

    # 1b) esplorazione (solo per scegliere nuovi podcast): per ogni parola i primi risultati di Apple in stato.json
    if cat.get('esplora'):
        stato['esplora'] = {}
        for term in cat['esplora'][:60]:
            aut = term.startswith('autore:')
            try:
                stato['esplora'][term] = [[str(r.get('collectionId')), r.get('collectionName'), r.get('artistName'), (r.get('releaseDate') or '')[:10], r.get('trackCount')]
                                          for r in itunes_cerca(term[7:] if aut else term, aut)[:200 if aut else 10]]
            except Exception as e:
                stato['esplora'][term] = f'errore: {e}'
            time.sleep(3.2)

    # 2) classifica Apple Podcasts Italia
    per_apple = {w['apple']: pid for pid, w in lavori.items() if w.get('apple')}
    try:
        top = classifica()[:TOP_N]
        stato['classifica'] = f'ok ({len(top)})'
    except Exception as e:
        top = []
        stato['classifica'] = f'errore: {e}'
    if top:
        for i, aid in enumerate(top):
            pid = per_apple.get(aid) or 'a' + aid
            if pid in lavori:
                lavori[pid]['top'] = i + 1
            else:
                lavori[pid] = {'apple': aid, 'cat': None, 'top': i + 1, 'visto': oggi()}
    else:                                                # senza classifica tengo quella di prima
        for i, pid in enumerate(velenco.get('top') or []):
            if pid in lavori:
                lavori[pid]['top'] = i + 1
            elif (vfeeds.get(pid) or {}).get('apple'):
                lavori[pid] = {'apple': vfeeds[pid]['apple'], 'cat': None, 'top': i + 1, 'visto': (vfeeds[pid] or {}).get('visto') or oggi()}
    limite = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=TIENI_GIORNI)).strftime('%Y-%m-%d')
    for pid, v in vfeeds.items():                        # usciti dalla classifica di recente: restano ancora un po'
        if pid not in lavori and DA_CLASSIFICA.match(pid) and v.get('apple') and v['apple'] not in per_apple and (v.get('visto') or '') >= limite:
            lavori[pid] = {'apple': v['apple'], 'cat': None, 'top': None, 'visto': v['visto']}

    # 3) dati di Apple (indirizzo del feed, copertina 600 px)
    info = {}
    try:
        info = itunes_info([w['apple'] for w in lavori.values() if w.get('apple')])
    except Exception as e:
        log('ricerca su Apple non riuscita:', e)
    for pid, w in lavori.items():
        a = info.get(w.get('apple') or '')
        if a:
            w['feed'] = w.get('feed') or https(a.get('feedUrl'))
            w['img'] = https(a.get('artworkUrl600') or a.get('artworkUrl100'))
            w['an'], w['aa'] = a.get('collectionName') or '', a.get('artistName') or ''
        elif w.get('apple') and not w.get('feed'):
            old = vfeeds.get(pid) or {}
            w['feed'] = old.get('feed') or ''            # Apple non ha risposto: uso l'indirizzo del giro prima

    # stesso feed di un podcast del catalogo (Apple a volte ha due schede per lo stesso podcast): resta quello del catalogo
    per_feed = {w['feed']: pid for pid, w in lavori.items() if w.get('feed') and not DA_CLASSIFICA.match(pid)}
    for pid in [k for k, w in lavori.items() if DA_CLASSIFICA.match(k) and w.get('feed') in per_feed]:
        dove = lavori[per_feed[lavori[pid]['feed']]]
        if lavori[pid].get('top') and not dove.get('top'):
            dove['top'] = lavori[pid]['top']
        del lavori[pid]

    # 4) feed
    def lavora(item):
        pid, w = item
        old = vfeeds.get(pid) or {}
        r = {'fonte': ('rai:' + w['rai']) if w.get('rai') else ('apple:' + w['apple']) if w.get('apple') else 'feed', 'feed': w.get('feed', '')}
        for k in ('apple', 'cercato', 'visto'):
            if w.get(k):
                r[k] = w[k]
        path = os.path.join(OUT, 's', pid + '.json')
        try:
            if w.get('rai'):
                show, eps, prove = leggi_rai(w['rai'])
            else:
                if not w.get('feed'):
                    raise ValueError('feed non trovato')
                same = not rileggi and old.get('feed') == w['feed'] and os.path.exists(path)
                st, data, hd = get(w['feed'], etag=old.get('etag') if same else None, lm=old.get('lm') if same else None,
                                   accept='application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5')
                if st == 304:
                    prev = leggi(path, None)
                    if not prev:
                        raise ValueError('copia precedente mancante')
                    r.update({k: old[k] for k in ('etag', 'lm', 'prove', 'esempi', 'altro') if k in old})
                    r.update({'esito': 'ok', 'eps': len(prev.get('eps') or []), 'ultimo': old.get('ultimo', '')})
                    return pid, w, r, prev
                show, eps, prove = leggi_rss(data)
                if hd.get('ETag'):
                    r['etag'] = hd.get('ETag')
                if hd.get('Last-Modified'):
                    r['lm'] = hd.get('Last-Modified')
            seen, uniq = set(), []
            for e in sorted(eps, key=lambda e: e['d'], reverse=True):
                if e['k'] not in seen:
                    seen.add(e['k']); uniq.append(e)
            eps = uniq[:MAX_EPS]
            if not eps:
                raise ValueError('nessun episodio ascoltabile' + (f' ({len(prove)} solo per abbonati)' if prove else ''))
            s = {'id': pid, 't': show['t'] or w.get('an') or w.get('nome') or pid, 'a': show['a'] or w.get('aa') or '',
                 'img': w.get('img') or show['img'], 'desc': show['desc'], 'link': show['link'], 'eps': eps}
            r.update({'esito': 'ok', 'eps': len(eps), 'ultimo': dt.datetime.fromtimestamp(eps[0]['d'], dt.timezone.utc).strftime('%Y-%m-%d') if eps[0]['d'] else ''})
            if prove:
                r['prove'], r['esempi'] = len(prove), prove[:3]
            if show.get('altro'):
                r['altro'] = show['altro']
            return pid, w, r, s
        except Exception as e:
            r['esito'] = f'errore: {type(e).__name__}: {e}'[:300]
            prev = leggi(path, None)                      # tengo l'ultima copia buona, se c'è
            return pid, w, r, prev

    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        risultati = list(ex.map(lavora, sorted(lavori.items())))

    # 5) scrittura
    shows, cambiati = [], 0
    for pid, w, r, s in risultati:
        stato['feeds'][pid] = r
        if not s or not s.get('eps'):
            continue
        cambiati += scrivi(os.path.join(OUT, 's', pid + '.json'), s)
        e0 = s['eps'][0]
        ent = {'id': pid, 't': s['t'], 'a': s['a'], 'img': s['img'], 'n': len(s['eps']),
               'ult': {'k': e0['k'], 't': e0['t'], 'd': e0['d'], 'dur': e0['dur'], 'u': e0['u']}}
        if w.get('cat'):
            ent['cat'] = w['cat']
        if w.get('top'):
            ent['top'] = w['top']
        if r.get('prove') and r['prove'] >= 3 and len(s['eps']) < r['prove']:
            ent['pv'] = 1                                # quasi solo puntate di prova: fuori dalla classifica
        shows.append(ent)
    pos = {p['id']: i for i, p in enumerate(cat['podcast'])}      # ordine del catalogo (scelto a mano), poi la classifica
    shows.sort(key=lambda e: (pos.get(e['id'], 10000 + (e.get('top') or 999)), e['id']))
    attivi = {e['id'] for e in shows}
    sdir = os.path.join(OUT, 's')
    if os.path.isdir(sdir):
        for fn in os.listdir(sdir):
            if fn.endswith('.json') and fn[:-5] not in attivi:
                os.remove(os.path.join(sdir, fn)); cambiati += 1
    ordine = [e['id'] for e in sorted((e for e in shows if e.get('top') and not e.get('pv')), key=lambda e: e['top'])]
    elenco = {'v': 1, 'cats': cat.get('categorie') or [], 'top': ordine, 'shows': shows}
    base = {k: v for k, v in velenco.items() if k != 'agg'}
    if base != elenco or cambiati:
        elenco['agg'] = int(time.time())
    else:
        elenco['agg'] = velenco.get('agg') or int(time.time())
    scrivi(os.path.join(OUT, 'elenco.json'), elenco)
    scrivi(os.path.join(OUT, 'stato.json'), stato, leggibile=True)
    ok = sum(1 for r in stato['feeds'].values() if r.get('esito', '').startswith('ok'))
    log(f"podcast: {ok}/{len(stato['feeds'])} feed buoni · classifica {stato['classifica']} · file cambiati {cambiati}")
    for pid, r in sorted(stato['feeds'].items()):
        if not r.get('esito', '').startswith('ok'):
            log(f'  {pid}: {r.get("esito")}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
