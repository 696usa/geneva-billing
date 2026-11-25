#!/usr/bin/env python3
"""Schwab feed loader for Geneva Billing.

Reads files that the office PC's Schwab Data Delivery sync put in the private Supabase
bucket custodian-feeds/schwab/, records each one in feed_files, and (once the Schwab
layouts are known) parses them into positions/activity. Until the parser is written it
logs the file names and the first line of each so the layout can be confirmed.

Env: SUPABASE_URL, SUPABASE_SERVICE_KEY
"""
import os, json, datetime as dt, requests

URL = os.environ['SUPABASE_URL'].rstrip('/'); KEY = os.environ['SUPABASE_SERVICE_KEY']
H = {'apikey': KEY, 'Authorization': 'Bearer ' + KEY}
BUCKET = 'custodian-feeds'; PREFIX = 'schwab/'

def rest_get(table, params):
    r = requests.get(f"{URL}/rest/v1/{table}", headers=H, params=params); r.raise_for_status(); return r.json()
def rest_post(table, rows, prefer='return=minimal'):
    r = requests.post(f"{URL}/rest/v1/{table}", headers={**H, 'Content-Type': 'application/json', 'Prefer': prefer}, data=json.dumps(rows)); r.raise_for_status()

def list_objects():
    out, offset = [], 0
    while True:
        r = requests.post(f"{URL}/storage/v1/object/list/{BUCKET}", headers={**H, 'Content-Type': 'application/json'},
                          data=json.dumps({'prefix': PREFIX, 'limit': 1000, 'offset': offset, 'sortBy': {'column': 'name', 'order': 'asc'}}))
        if r.status_code == 404: return []          # bucket not created yet
        r.raise_for_status(); batch = [o for o in r.json() if o.get('id')]
        out += batch
        if len(batch) < 1000: return out
        offset += 1000

def download(name):
    r = requests.get(f"{URL}/storage/v1/object/{BUCKET}/{PREFIX}{name}", headers=H); r.raise_for_status(); return r.content

def parse_schwab(name, data):
    """TODO once Schwab's core file layouts are in hand. Returns (positions_rows, activity_rows, note)."""
    head = data[:400].decode('latin-1', 'replace').splitlines()[:2]
    return [], [], 'unparsed; first line: ' + (head[0][:160] if head else '(empty)')

def main():
    objs = list_objects()
    if not objs: print('No Schwab files in bucket yet.'); return
    done = {r['name'] for r in rest_get('feed_files', {'select': 'name', 'custodian': 'eq.Schwab'})}
    new = [o for o in objs if o['name'] not in done]
    if not new: print('No new Schwab files.'); return
    log = []
    for o in new:
        data = download(o['name'])
        pos, act, note = parse_schwab(o['name'], data)
        # TODO: insert pos/act like pershing_pull.py once parsing exists
        rest_post('feed_files', [dict(custodian='Schwab', name=o['name'], data_date=None,
                                      processed_at=dt.datetime.utcnow().isoformat(), note=note)],
                  prefer='resolution=merge-duplicates,return=minimal')
        log.append(f"{o['name']} ({len(data)} bytes): {note}")
    rest_post('feed_log', [dict(custodian='Schwab', message='\n'.join(log))])
    print('\n'.join(log))

if __name__ == '__main__':
    main()
