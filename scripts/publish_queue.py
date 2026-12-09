"""Publicador en la nube de Titan Manager (GitHub Actions, sin IA).

Lee queue/*.json y publica en Instagram o Threads lo que ya toca (publish_at <= ahora), como mucho
una publicación por red en cada ejecución para no amontonar. Lo publicado pasa a done/, lo que falla a
failed/ con el motivo. Los tokens vienen de los secretos del repositorio (nunca están en el código).

Formato de cada elemento de la cola (lo escribe studio/publish/queue_add.py desde el portátil):
{
  "id": "2026-12-10-ig-...", "piece_id": "...", "network": "instagram" | "threads",
  "kind": "reel" | "carousel" | "image" | "text" | "video",
  "publish_at": "2026-12-10T18:30:00+01:00",
  "caption": "...", "media": ["https://raw.githubusercontent.com/..."], "replies": ["..."]
}
"""
import datetime as dt
import json
import os
import pathlib
import sys
import time

import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
QUEUE, DONE, FAILED = ROOT / 'queue', ROOT / 'done', ROOT / 'failed'
IG_API = 'https://graph.facebook.com/v23.0'
TH_API = 'https://graph.threads.net/v1.0'


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def parse(ts):
    d = dt.datetime.fromisoformat(ts)
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def check(r):
    j = r.json()
    if 'error' in j:
        raise RuntimeError(json.dumps(j['error'])[:400])
    return j


def wait_ig(cid, tk):
    for _ in range(90):
        j = check(requests.get(f'{IG_API}/{cid}', params={'fields': 'status_code', 'access_token': tk}, timeout=30))
        if j.get('status_code') == 'FINISHED':
            return
        if j.get('status_code') == 'ERROR':
            raise RuntimeError(f'contenedor de Instagram con error: {j}')
        time.sleep(10)
    raise RuntimeError('Instagram no terminó de procesar el vídeo en 15 min')


def publish_instagram(it):
    uid, tk = os.environ['IG_USER_ID'], os.environ['IG_ACCESS_TOKEN']
    kind, cap, media = it['kind'], it.get('caption', ''), it.get('media', [])
    if kind == 'reel':
        c = check(requests.post(f'{IG_API}/{uid}/media', data={'media_type': 'REELS', 'video_url': media[0], 'caption': cap, 'share_to_feed': 'true', 'access_token': tk}, timeout=60))
        cid = c['id']
    elif kind == 'carousel':
        kids = []
        for url in media:
            k = check(requests.post(f'{IG_API}/{uid}/media', data={'image_url': url, 'is_carousel_item': 'true', 'access_token': tk}, timeout=60))
            kids.append(k['id'])
        c = check(requests.post(f'{IG_API}/{uid}/media', data={'media_type': 'CAROUSEL', 'children': ','.join(kids), 'caption': cap, 'access_token': tk}, timeout=60))
        cid = c['id']
    elif kind == 'image':
        c = check(requests.post(f'{IG_API}/{uid}/media', data={'image_url': media[0], 'caption': cap, 'access_token': tk}, timeout=60))
        cid = c['id']
    else:
        raise RuntimeError(f'tipo no soportado en Instagram: {kind}')
    wait_ig(cid, tk)
    p = check(requests.post(f'{IG_API}/{uid}/media_publish', data={'creation_id': cid, 'access_token': tk}, timeout=60))
    info = check(requests.get(f'{IG_API}/{p["id"]}', params={'fields': 'permalink,timestamp', 'access_token': tk}, timeout=30))
    return {'media_id': p['id'], 'permalink': info.get('permalink'), 'published_at': info.get('timestamp')}


def threads_post(uid, tk, data):
    c = check(requests.post(f'{TH_API}/{uid}/threads', data={**data, 'access_token': tk}, timeout=60))
    for _ in range(60):
        s = check(requests.get(f'{TH_API}/{c["id"]}', params={'fields': 'status,error_message', 'access_token': tk}, timeout=30))
        if s.get('status') in (None, 'FINISHED'):
            break
        if s.get('status') == 'ERROR':
            raise RuntimeError(f'Threads: {s.get("error_message")}')
        time.sleep(5)
    p = check(requests.post(f'{TH_API}/{uid}/threads_publish', data={'creation_id': c['id'], 'access_token': tk}, timeout=60))
    return p['id']


def publish_threads(it):
    uid, tk = os.environ['THREADS_USER_ID'], os.environ['THREADS_ACCESS_TOKEN']
    kind, text, media = it['kind'], it.get('caption', ''), it.get('media', [])
    data = {'text': text}
    if kind == 'video' and media:
        data.update(media_type='VIDEO', video_url=media[0])
    elif kind == 'image' and media:
        data.update(media_type='IMAGE', image_url=media[0])
    else:
        data.update(media_type='TEXT')
    first = threads_post(uid, tk, data)
    last = first
    for r in it.get('replies', []):
        last = threads_post(uid, tk, {'media_type': 'TEXT', 'text': r, 'reply_to_id': last})
    info = check(requests.get(f'{TH_API}/{first}', params={'fields': 'permalink,timestamp', 'access_token': tk}, timeout=30))
    return {'media_id': first, 'permalink': info.get('permalink'), 'published_at': info.get('timestamp')}


def main():
    for d in (DONE, FAILED):
        d.mkdir(exist_ok=True)
    items = []
    for f in sorted(QUEUE.glob('*.json')):
        try:
            it = json.loads(f.read_text(encoding='utf-8'))
            items.append((parse(it['publish_at']), f, it))
        except Exception as e:  # elemento roto: a failed/
            f.rename(FAILED / f.name)
            print('roto', f.name, e)
    used = set()
    for when, f, it in sorted(items, key=lambda x: x[0]):
        net = it.get('network')
        if when > now_utc() or net in used:
            continue
        used.add(net)
        try:
            res = publish_instagram(it) if net == 'instagram' else publish_threads(it) if net == 'threads' else None
            if res is None:
                raise RuntimeError(f'red no soportada: {net}')
            it['result'] = res
            (DONE / f.name).write_text(json.dumps(it, ensure_ascii=False, indent=1), encoding='utf-8')
            print('publicado', f.name, res.get('permalink'))
        except Exception as e:
            it['error'] = str(e)[:500]
            it['failed_at'] = now_utc().isoformat()
            (FAILED / f.name).write_text(json.dumps(it, ensure_ascii=False, indent=1), encoding='utf-8')
            print('fallo', f.name, it['error'])
        f.unlink()
    return 0


if __name__ == '__main__':
    sys.exit(main())
