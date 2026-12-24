#!/usr/bin/env python3
"""Schwab feed loader for Geneva Billing.

The office PC's Schwab Data Delivery sync puts each day's files in the private Supabase
bucket custodian-feeds/schwab/. This job reads the new ones and loads:
  CRS<date>.RPS  (B/D Core Reconciliation Position)  -> positions + cash for that business date
  CRS<date>.TRN  (B/D Core Transaction)              -> activity
There is one RPS and one TRN per master account per day (same file name inside each).
ACC / SEC and the cost-basis files are recorded but not needed (RPS/TRN carry titles,
tickers, CUSIPs and prices themselves).

Files are pipe-delimited with header rows (H2/H3 for D1 records, H4/H5 for D2 records);
columns are looked up by header name, so Schwab appending columns does not break the load.

Cash per account = "Net Credit Debit" (cash + bank sweep) and "Margin Balance" (margin
cash, which already includes trades not yet settled). Positions include unsettled buys,
so both rows are needed for the account total to equal its net value.

Env: SUPABASE_URL, SUPABASE_SERVICE_KEY
Flags: --local DIR  read files from DIR instead of the bucket
       --dry-run    print what would be written, write nothing (pretends every account is set up)
       --reload     process files again even if already recorded
"""
import os, sys, io, re, json, uuid, zipfile, argparse, datetime as dt

BUCKET = 'custodian-feeds'; PREFIX = 'schwab/'

# ---------------------------------------------------------------- file parsing
def unwrap(name, data):
    """Return [(member_name, text)] - Data Delivery may leave files zipped or extracted."""
    if data[:2] == b'PK':
        out = []
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for m in z.namelist():
                if not m.endswith('/'): out.append((m, z.read(m).decode('latin-1')))
        return out
    return [(name, data.decode('latin-1'))]

def fnum(s):
    s = (s or '').strip()
    try: return float(s)
    except ValueError: return 0.0

def ymd(s):
    s = (s or '').strip()
    return f"{s[:4]}-{s[4:6]}-{s[6:]}" if len(s) == 8 and s.isdigit() and s != '00000000' else None

def acct_no(s):
    """Schwab pads account numbers to 10 digits; the real number is 8."""
    return re.sub(r'\D', '', s or '').lstrip('0')

def read_records(text):
    """-> (file_type, business_date, {record_id: [dict,...]}, master). Column name = header line 1 + ' ' + header line 2."""
    lines = [l for l in text.splitlines() if l.strip()]
    if not lines or not lines[0].startswith('H1|'): return None, None, {}, ''
    h1 = [x.strip() for x in lines[0].split('|')]
    ftype, bdate, master = h1[5], ymd(h1[4]), acct_no(h1[2])
    recs = {}; cols = None; pend = None
    for ln in lines[1:]:
        f = ln.split('|'); tag = f[0]
        if tag in ('H2', 'H4'): pend = f
        elif tag in ('H3', 'H5') and pend is not None:
            cols = [(' '.join((a.strip() + ' ' + b.strip()).split())) for a, b in zip(pend, f)]; pend = None
        elif tag[:1] == 'D' and cols:
            row = {}
            for i, c in enumerate(cols):
                if c and c not in row and i < len(f): row[c] = f[i].strip()   # first occurrence wins (later repeats are "underlying" columns)
            recs.setdefault(tag, []).append(row)
        elif tag == 'T1':
            want = int(f[6]) if len(f) > 6 and f[6].strip().isdigit() else None
            got = sum(len(v) for v in recs.values())
            if want is not None and want != got: raise ValueError(f'{ftype}: trailer says {want} records, read {got}')
    return ftype, bdate, recs, master

def parse_rps(recs):
    """-> (positions, balances). positions: acct, sec, cusip, desc, value, qty, rule. balances: acct, title, net_credit, margin, net_mv, net_mv_cash."""
    pos = []
    for r in recs.get('D1', []):
        desc = ' '.join(x for x in (r.get('Security Description Line 1', ''), r.get('Security Description Line 2', '')) if x)
        pos.append(dict(acct=acct_no(r['Account ID']), sec=r.get('Ticker Symbol', '') or r.get('CUSIP', ''), cusip=r.get('CUSIP', ''),
                        desc=' '.join(desc.split()), value=fnum(r.get('Market Value Settled/Unsettled')),
                        qty=fnum(r.get('Quantity Settled/Unsettled')), rule=r.get('Accounting Rule Code', '')))
    bal = []
    for r in recs.get('D2', []):
        title = ' '.join(x for x in (r.get('Account Title Line 1', ''), r.get('Account Title Line 2', '')) if x)
        bal.append(dict(acct=acct_no(r['Account ID']), title=title, net_credit=fnum(r.get('Net Credit Debit')), margin=fnum(r.get('Margin Balance')),
                        net_mv=fnum(r.get('Net MV Positions')), net_mv_cash=fnum(r.get('Net MV Plus Cash'))))
    return pos, bal

def act_type(r):
    sb, src, cat = r.get('SB CD', ''), r.get('Tran SrCde', ''), r.get('Transaction Category', '')
    desc = r.get('Transaction Source Code Description', ''); tt = r.get('Trade TypCd', '').upper()
    if sb == 'RD' or src == 'RID': return 'Reinvestment'
    if r.get('TR CD') == 'TR' and tt in ('BUY', 'SELL'): return tt.title()
    if src in ('BKSWP', 'BRSWP') or 'SWEEP' in desc: return 'Bank sweep'
    if sb == 'IN' or src == 'INT': return 'Interest'
    if sb == 'DV': return 'Interest' if 'INT' in desc.upper().split() or 'INTEREST' in desc.upper() else 'Dividend'
    if sb == 'FE' or 'FEE' in desc.upper(): return 'Fee'
    if sb == 'JR' or 'JOURNAL' in desc.upper() or src in ('$JNL', 'JNL') or 'TRF BTWN' in desc.upper(): return 'Journal'
    if 'MONEYLINK' in desc.upper() or src == 'PDEFT': return 'ACH'
    if 'WIRE' in desc.upper(): return 'Wire'
    if 'CHECK' in desc.upper(): return 'Check'
    return (desc or cat or src or 'Other').title()

def parse_trn(recs):
    out = []
    for r in recs.get('D1', []):
        typ = act_type(r); credit = r.get('Debit Credit', '').upper().startswith('C')
        amt = abs(fnum(r.get('Net Amount'))) or abs(fnum(r.get('Gross Amount')))
        qty = abs(fnum(r.get('Quantity')))
        if typ == 'Sell': qty = -qty
        cash = r.get('Ly St', '') == 'ca'
        # a security moved in or out without a trade carries no cash amount: value it at the day's closing price
        if not amt and qty and not cash and r.get('Transaction Category', '') == 'Security Transfers':
            px = abs(fnum(r.get('Closing Price'))) or abs(fnum(r.get('Price')))
            typ = 'Security transfer'; amt = round(qty * px, 2); credit = fnum(r.get('Quantity')) >= 0
        det = ' '.join(r.get('Transaction Detail Description', '').split())
        srcd = r.get('Transaction Source Code Description', '')
        out.append(dict(acct=acct_no(r['Account ID']), date=ymd(r.get('Trade Date')) or ymd(r.get('Business Date')), type=typ,
                        sec='CASH' if cash else (r.get('Ticker Symbol', '') or r.get('CUSIP', '')), cusip='' if cash else r.get('CUSIP', ''),
                        desc=(det + (' - ' + srcd.title() if srcd and typ not in ('Buy', 'Sell') else ''))[:200],
                        qty=qty or None, amount=round(amt if credit else -amt, 2) if amt else None))
    return out

# ---------------------------------------------------------------- supabase
class DB:
    def __init__(self, url, key):
        import requests; self.rq = requests
        self.base = url.rstrip('/'); self.url = self.base + '/rest/v1'
        self.h = {'apikey': key, 'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}
    def get(self, table, params):
        out = []; off = 0
        while True:
            r = self.rq.get(f"{self.url}/{table}", headers={**self.h, 'Range': f'{off}-{off+999}'}, params=params); r.raise_for_status()
            d = r.json(); out += d
            if len(d) < 1000: return out
            off += 1000
    def insert(self, table, rows):
        for i in range(0, len(rows), 500):
            r = self.rq.post(f"{self.url}/{table}", headers={**self.h, 'Prefer': 'return=minimal'}, data=json.dumps(rows[i:i+500])); r.raise_for_status()
    def delete(self, table, params):
        r = self.rq.delete(f"{self.url}/{table}", headers=self.h, params=params); r.raise_for_status()
    def upsert(self, table, rows, on):
        r = self.rq.post(f"{self.url}/{table}", headers={**self.h, 'Prefer': 'resolution=merge-duplicates,return=minimal'}, params={'on_conflict': on}, data=json.dumps(rows)); r.raise_for_status()
    def list_objects(self):
        out, offset = [], 0
        while True:
            r = self.rq.post(f"{self.base}/storage/v1/object/list/{BUCKET}", headers=self.h,
                             data=json.dumps({'prefix': PREFIX, 'limit': 1000, 'offset': offset, 'sortBy': {'column': 'name', 'order': 'asc'}}))
            if r.status_code in (400, 404): return out          # bucket not created yet
            r.raise_for_status(); batch = [o['name'] for o in r.json() if o.get('id')]
            out += batch
            if len(batch) < 1000: return out
            offset += 1000
    def download(self, name):
        r = self.rq.get(f"{self.base}/storage/v1/object/{BUCKET}/{PREFIX}{name}", headers=self.h); r.raise_for_status(); return r.content

# ---------------------------------------------------------------- load
def has_column(db, table, col):
    """True when the table already has this column (the app adds new columns the next time it is opened)."""
    try: db.get(table, {'select': col, 'limit': '1'}); return True
    except Exception: return False

def load(db, files, dry=False):
    has_qty = True if dry else has_column(db, 'positions', 'quantity')
    """files: {name: bytes}. Returns log lines."""
    norm = lambda s: re.sub(r'\D', '', s or '').lstrip('0')
    days = {}; note = {}; fdate = {}
    for name in sorted(files):
        try:
            for member, text in unwrap(name, files[name]):
                ftype, d, recs, master = read_records(text)
                # one file per master account per day; keep each master separately so they never overwrite each other
                if ftype == 'BDRECPOS': days.setdefault(d, {}).setdefault('RPS', {})[master] = recs; note[name] = f'positions, master {master}'; fdate[name] = d
                elif ftype == 'BDTRNACT': days.setdefault(d, {}).setdefault('TRN', {})[master] = recs; note[name] = f'activity, master {master}'; fdate[name] = d
                else: note.setdefault(name, f'not needed ({ftype or "unknown format"})'); fdate.setdefault(name, d)
        except Exception as e:
            note[name] = f'ERROR {e}'[:300]

    if dry:
        seen = {acct_no(r['Account ID']) for k in days.values() for bym in k.values() for recs in bym.values() for rr in recs.values() for r in rr}
        accts = [dict(id='acct-' + n, number=n, custodian='Schwab') for n in sorted(seen)]
    else:
        accts = db.get('accounts', {'select': 'id,number,custodian'})
    by_num = {norm(a['number']): a for a in accts if norm(a['number'])}
    last4 = lambda n: '...' + n[-4:]
    log = [f"{n}: {note[n]}" for n in sorted(note) if note[n].startswith('ERROR')]

    # A Schwab account that is not in the app yet is added automatically (its own client, named as Schwab titles it,
    # unless a client with exactly that name already exists). Nothing is grouped into households.
    if not dry:
        new = {}
        for d in sorted(x for x in days if x):
            for recs in days[d].get('RPS', {}).values():
                for r in recs.get('D2', []):
                    n = acct_no(r['Account ID'])
                    if n and n not in by_num and n not in new:
                        new[n] = ' '.join(' '.join(x for x in (r.get('Account Title Line 1', ''), r.get('Account Title Line 2', '')) if x).split()) or f'Schwab {n}'
        if new:
            clients = {c['name'].strip().upper(): c['id'] for c in db.get('clients', {'select': 'id,name'})}
            add_c, add_a, made = [], [], []
            for n, title in sorted(new.items()):
                cid = clients.get(title.upper())
                if not cid:
                    cid = str(uuid.uuid4()); clients[title.upper()] = cid; add_c.append(dict(id=cid, name=title))
                a = dict(id=str(uuid.uuid4()), client_id=cid, custodian='Schwab', number=n, nickname='')
                add_a.append(a); by_num[n] = a; accts.append(a); made.append(f"{last4(n)} {title}")
            if add_c: db.insert('clients', add_c)
            db.insert('accounts', add_a)
            log.append(f"NEW: added {len(add_a)} Schwab account(s) to the app ({len(add_c)} new client(s)) - check their fee schedule: " + ', '.join(made[:40]) + (' ...' if len(made) > 40 else ''))

    for d in sorted(x for x in days if x):
        k = days[d]
        if 'RPS' in k:
            pos, bal = [], []
            got = set()     # an account can sit under two master accounts (one master is a sub-group of the other): load it once
            for m in sorted(k['RPS'], key=lambda m: -len(k['RPS'][m].get('D2', []))):
                p_, b_ = parse_rps(k['RPS'][m]); here = {b['acct'] for b in b_} | {p['acct'] for p in p_}
                pos += [p for p in p_ if p['acct'] not in got]; bal += [b for b in b_ if b['acct'] not in got]; got |= here
            rows = {}; unknown = {}; check = []
            for p in pos:
                a = by_num.get(p['acct'])
                if not a: unknown.setdefault(p['acct'], ''); continue
                if p['qty'] == 0 and p['value'] == 0: continue
                key = (a['id'], p['rule'], p['cusip'] or p['sec'])
                if key in rows: rows[key]['value'] = round(rows[key]['value'] + p['value'], 2); rows[key]['quantity'] = round((rows[key]['quantity'] or 0) + p['qty'], 5)
                else: rows[key] = dict(account_id=a['id'], as_of=d, sec_id=p['sec'], cusip=p['cusip'], descr=p['desc'], value=round(p['value'], 2), acct_type=p['rule'], quantity=round(p['qty'], 5))
            for b in bal:
                a = by_num.get(b['acct'])
                if not a: unknown[b['acct']] = b['title']; continue
                if b['net_credit']: rows[(a['id'], 'CASH', '$')] = dict(account_id=a['id'], as_of=d, sec_id='CASH', cusip='', descr='Cash and bank sweep', value=round(b['net_credit'], 2), acct_type='CASH')
                if b['margin']: rows[(a['id'], 'MARGIN', '$')] = dict(account_id=a['id'], as_of=d, sec_id='CASH', cusip='', descr='Margin balance (includes unsettled trades)', value=round(b['margin'], 2), acct_type='MARGIN')
                # reconcile to Schwab's own totals for the account
                mine = sum(r['value'] for r in rows.values() if r['account_id'] == a['id'])
                theirs = b['net_mv_cash'] + b['margin']
                if abs(mine - theirs) > 0.05: check.append(f"{last4(b['acct'])} loaded {mine:,.2f} vs Schwab {theirs:,.2f}")
            out = list(rows.values()); ids = sorted({r['account_id'] for r in out})
            for r in out:                                   # every row carries the same columns; cash has no share quantity
                if has_qty: r.setdefault('quantity', None)
                else: r.pop('quantity', None)
            log.append(f"{d}: positions {len(out)} rows across {len(ids)} accounts, total {sum(r['value'] for r in out):,.2f} (master {', '.join(sorted(k['RPS']))})")
            if check: log.append('WARNING totals differ from Schwab balance record: ' + '; '.join(check[:8]))
            if unknown: log.append(f"{d}: {len(unknown)} Schwab account(s) not set up in app (add them with the full account number): " + ', '.join(f"{last4(n)} {t}".strip() for n, t in sorted(unknown.items())[:40]) + (' ...' if len(unknown) > 40 else ''))
            zero = [r for r in out if not r['value'] and r['sec_id'] != 'CASH']
            if zero: log.append(f"WARNING {len(zero)} position(s) priced at 0: " + ', '.join(r['sec_id'] for r in zero[:12]))
            if dry:
                for r in out[:6] + [r for r in out if r['sec_id'] == 'CASH'][:4]: print('  POS', r)
            elif ids:
                for i in range(0, len(ids), 200):
                    db.delete('positions', {'as_of': f'eq.{d}', 'account_id': 'in.(' + ','.join(ids[i:i+200]) + ')'})
                db.insert('positions', out)
        got = set()
        for m in sorted(k.get('TRN', {}), key=lambda m: -len(k['TRN'][m].get('D1', []))):
            rows = parse_trn(k['TRN'][m]); out = []; batch_id = str(uuid.uuid4()); bname = f'Schwab TRN {d} master {m}'
            here = {r['acct'] for r in rows}; skip = got & here; got |= here
            for r in rows:
                a = by_num.get(r['acct'])
                if not a or not r['date'] or r['acct'] in skip: continue
                out.append(dict(id=str(uuid.uuid4()), batch_id=batch_id, account_id=a['id'], trade_date=r['date'], act_type=r['type'],
                                sec_id=r['sec'], cusip=r['cusip'], descr=r['desc'], amount=r['amount'], quantity=r['qty']))
            log.append(f"{d}: activity {len(out)} rows (of {len(rows)} in file, master {m})")
            if dry:
                for r in out[:10]: print('  ACT', {x: r[x] for x in ('trade_date', 'act_type', 'sec_id', 'quantity', 'amount', 'descr')})
            else:
                db.delete('activity_batches', {'name': f'eq.{bname}'})     # reloading a day replaces it (activity rows cascade)
                # the same account's activity may already be loaded from the other master's file for this day (earlier run): remove it
                others = [b['id'] for b in db.get('activity_batches', {'select': 'id,name', 'name': f'like.Schwab TRN {d} master*'})]
                aids = sorted({r['account_id'] for r in out})
                for i in range(0, len(aids), 100):
                    if others: db.delete('activity', {'batch_id': 'in.(' + ','.join(others) + ')', 'account_id': 'in.(' + ','.join(aids[i:i+100]) + ')'})
                if out:
                    db.insert('activity_batches', [dict(id=batch_id, name=bname, row_count=len(out))])
                    db.insert('activity', out)
    if not dry and note:
        db.upsert('feed_files', [dict(custodian='Schwab', name=n, data_date=fdate.get(n), processed_at=dt.datetime.utcnow().isoformat(), note=note[n]) for n in note], 'custodian,name')
    return log, note

def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--dry-run', action='store_true'); ap.add_argument('--local'); ap.add_argument('--reload', action='store_true'); args = ap.parse_args()
    db = None if args.dry_run else DB(os.environ['SUPABASE_URL'], os.environ['SUPABASE_SERVICE_KEY'])
    files = {}
    if args.local:
        for f in sorted(os.listdir(args.local)):
            p = os.path.join(args.local, f)
            if os.path.isfile(p): files[f] = open(p, 'rb').read()
    else:
        names = db.list_objects()
        if not names: print('No Schwab files in bucket yet.'); return
        done = set() if args.reload else {r['name'] for r in db.get('feed_files', {'select': 'name,note', 'custodian': 'eq.Schwab'}) if not r['note'].startswith('ERROR')}
        for n in names:
            if n not in done: files[n] = db.download(n)
    if not files: print('No new Schwab files.'); return
    print('Files:', ', '.join(sorted(files)))
    log, note = load(db, files, args.dry_run)
    for l in log: print(l)
    if db and log: db.insert('feed_log', [dict(custodian='Schwab', message='\n'.join(log[-12:]))])

if __name__ == '__main__':
    main()
