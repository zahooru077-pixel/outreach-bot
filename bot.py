# Outreach bot for Usama Zahoor (medical billing / RCM, behavioral health).
# Runs on GitHub Actions. Each run: top up leads from the NPI list, write a personal line with Groq,
# send up to PER_RUN emails through Gmail, log each send to the tracker sheet.
# Sends only between 18:30 and 08:00 Lahore time, at most DAILY_CAP per window.
import os, re, sys, json, csv, time, random, hashlib, smtplib, imaplib, email as EML, datetime, traceback, html as H, concurrent.futures as cf
from email.message import EmailMessage
import requests
import probe_lib as P

PER_RUN = int(os.environ.get('PER_RUN', 25))
DAILY_CAP = int(os.environ.get('DAILY_CAP', 200))
GAP = (45, 75)                      # seconds between emails
FROM = os.environ.get('GMAIL_USER', 'zahooru077@gmail.com')
APP_PW = os.environ.get('GMAIL_APP_PASSWORD', '').replace(' ', '')
GROQ = os.environ.get('GROQ_API_KEY', '')
SHEET_URL = os.environ.get('SHEET_WEBHOOK', '')
SHEET_KEY = os.environ.get('SHEET_SECRET', '')
PK = datetime.timezone(datetime.timedelta(hours=5))
D = 'data/'
T0 = time.time()
PROBE_CAP = int(os.environ.get('PROBE_CAP_MIN', 13)) * 60   # website checks stop here
WRITE_CAP = int(os.environ.get('WRITE_CAP_MIN', 14)) * 60   # personal lines stop here
BUDGET = int(os.environ.get('BUDGET_MIN', 36)) * 60   # stop sending before GitHub's job timeout
GROQ_MODELS = ['openai/gpt-oss-120b', 'qwen/qwen3.8-27b', 'openai/gpt-oss-20b']
FATAL = []

def alert(msg):
    # Problems show up three ways: the run log, a red 'BOT ALERT' row in the tracker, and (via exit code) GitHub's failure email.
    print('ALERT', msg, flush=True); FATAL.append(msg)
    try:
        if SHEET_URL:
            requests.post(SHEET_URL, timeout=30, json={'secret': SHEET_KEY, 'practice': 'BOT ALERT', 'email': '', 'version': '',
                'subject': str(msg)[:300], 'status': 'Bot error', 'date': datetime.datetime.now(PK).date().isoformat(), 'followup': ''})
    except Exception: pass

def hsh(e): return hashlib.sha256(e.strip().lower().encode()).hexdigest()[:16]
def load(p, dflt):
    try: return json.load(open(D + p))
    except Exception: return dflt
sent = set(open(D + 'sent_hashes.txt').read().split()) if os.path.exists(D + 'sent_hashes.txt') else set()
stats = load('stats.json', {})
queue = []

def save_state():
    # written after every single send, so a crash or timeout can never cause a resend
    json.dump(dict(sorted(stats.items())[-14:]), open(D + 'stats.json', 'w'))
    open(D + 'sent_hashes.txt', 'w').write('\n'.join(sorted(sent)) + '\n')
    with open(D + 'queue.jsonl', 'w') as f:
        for q in queue: f.write(json.dumps(q) + '\n')
    open(D + 'heartbeat.txt', 'w').write(datetime.datetime.now(PK).isoformat() + '\n')   # keeps the repo active so GitHub never disables the schedule


# ---------- sending window ----------
now = datetime.datetime.now(PK)
start = now.replace(hour=18, minute=30, second=0, microsecond=0)
if now < start: start -= datetime.timedelta(days=1)
end = start + datetime.timedelta(hours=13.5)
win = start.date().isoformat()
done_today = stats.get(win, 0)
FIND_ONLY = os.environ.get('FIND_ONLY') == '1'   # daytime runs: only find and queue leads, never send
DRY = os.environ.get('DRY_RUN') == '1'      # full run (leads, search, personal lines, sheet pull) but sends nothing and logs nothing
if os.environ.get('FORCE_OFF') == '1' and not DRY:
    print('paused (PAUSED=1)'); allowed = 0
elif now >= end and not DRY:
    print('outside sending window'); allowed = 0
else:
    allowed = max(0, min(PER_RUN, DAILY_CAP - done_today))
print('window', win, 'sent so far', done_today, 'allowed now', allowed, flush=True)

# ---------- templates ----------
vers = {}
for m in re.finditer(r'=== VERSION (\w):.*?===\n(.*?)(?=\n=== VERSION|\Z)', open('templates.txt').read(), re.S):
    blk = m.group(2).strip(); vers[m.group(1)] = blk.split('\n', 1)[1].strip()
OPEN = ["I'm Usama Zahoor, a senior medical biller who focuses on behavioral health claims",
        "My name is Usama Zahoor, and I'm a senior medical biller who focuses on behavioral health claims",
        "I'm Usama Zahoor, a senior medical biller and RCM specialist who focuses on behavioral health claims"]
ASK = ["Would it be worth a short call to see if this fits how your practice runs?",
       "Would you be open to a short call to see if this could help your team?",
       "If it's useful, would a quick call this week or next work for you?"]
SUBJ = {'A': ['Would you be open to working with me on your billing?', 'Question about your billing'],
        'B': ['Would you be open to working with me on your psychiatry billing?', 'Question about your psychiatry billing'],
        'C': ['Would you be open to working with me on your billing?', 'Taking insurance billing off your plate']}

def fix_caps(t):
    # NPI names arrive in ALL CAPS ("ACCESS TO PSYCHIATRY, INC."): soften runs of 2+ capital words, keep lone acronyms (IOP, HIPAA)
    t = re.sub(r',?\s*\b(LLC|PLLC|INC|LTD|CORP)\b\.?', '', str(t))
    return re.sub(r"\b[A-Z][A-Z'&]+(?:[ ]+[A-Z][A-Z'&]+)+\b", lambda m: m.group(0).title(), t)

def build(lead):
    lead['line'] = fix_caps(lead.get('line', '')); lead['subject'] = fix_caps(lead.get('subject') or '')
    body = vers[lead['version']]
    body = body.replace(OPEN[0], random.choice(OPEN), 1).replace(ASK[0], random.choice(ASK), 1)
    parts = body.split('\n\n'); parts.insert(1, lead['line'].strip()); body = '\n\n'.join(parts)
    g = (lead.get('greet') or '').strip()
    if g and g != 'Hello': body = body.replace('Hi there,', g + ',', 1)
    return (lead.get('subject') or random.choice(SUBJ[lead['version']])).strip(), body

# ---------- Groq: personal line + subject ----------
BANNED = re.compile(r'https?://|www\.|\bfree\b|no cost|remote|pakistan|lahore|offshore|guarantee|!', re.I)
def groq_write(practice, kind, site_text):
    prompt = f"""You write one opening sentence for a cold email from a US-focused medical biller to a mental health practice.
Practice: {practice}. Type: {kind}.
Website text (may be messy):
{site_text[:2500]}

Return JSON only: {{"fit": true/false, "line": "...", "subject": "..."}}
fit=false if this is not an outpatient/residential mental health or addiction treatment provider that bills insurance, or if it is a hospital, school, government body, or a billing company.
line: one natural sentence (max 30 words) showing you looked at their site, e.g. "I came across X and saw that you offer ...". Plain, warm, specific. No praise words like amazing. No links, no prices, no word "free", no mention of location of the sender or remote work.
subject: max 9 words, a plain question asking if they'd be open to working with me on their billing, mentions the practice's short name. Write as one person (I/me), never "we" or "us". No dashes, colons or emojis. Not salesy."""
    if not GROQ: return 'QUOTA'
    quota_hits = 0
    for model in GROQ_MODELS:
        for _ in range(3):
            try:
                r = requests.post('https://api.groq.com/openai/v1/chat/completions', timeout=60,
                    headers={'Authorization': 'Bearer ' + GROQ},
                    json={'model': model, 'temperature': 0.5, 'response_format': {'type': 'json_object'},
                          'messages': [{'role': 'user', 'content': prompt}]})
                if r.status_code == 429:
                    if 'per day' in r.text.lower() or float(r.headers.get('retry-after') or 0) > 90: quota_hits += 1; break   # daily quota -> next model
                    time.sleep(20); continue
                if r.status_code in (400, 404) and 'model' in r.text.lower(): break      # model retired -> next model
                if r.status_code == 401: alert('Groq key rejected (401). Replace GROQ_API_KEY in GitHub secrets.'); return 'DEAD'
                if r.status_code >= 500: time.sleep(10); continue
                j = json.loads(r.json()['choices'][0]['message']['content'])
                if not j.get('fit'): return None
                line, subj = str(j['line']).strip(), str(j['subject']).strip()
                subj = re.sub(r'\s*[\u2013\u2014:]\s*', ', ', subj).strip(' ,')
                if re.search(r'\b(we|us|our)\b', subj, re.I): subj = ''
                subj = re.sub(r'^([A-Z][\w&\' ]{2,40}?) (would|open|interested|could)\b', r'\1, \2', subj)
                line = line.translate({0x2010: '-', 0x2011: '-', 0x2012: '-', 0x2013: '-', 0x2014: ', ', 0x2018: "'", 0x2019: "'", 0x201c: '"', 0x201d: '"', 0xa0: ' '})
                if BANNED.search(line) or (subj and BANNED.search(subj)) or len(line) > 260 or not line: return None
                return line, subj
            except Exception as e:
                print('groq err', model, e, flush=True); time.sleep(5)
    if quota_hits:
        g = gemini_write(prompt)          # Groq out for today: Gemini (free) writes the line instead
        return g if g != 'QUOTA' else 'QUOTA'
    return None

GEMINI = os.environ.get('GEMINI_API_KEY', '')
GEMINI_DEAD = []
def gemini_write(prompt):
    if not GEMINI or GEMINI_DEAD: return 'QUOTA'
    for model in ('gemini-3.5-flash-lite', 'gemini-flash-lite-latest'):
        for _ in range(2):
            try:
                r = requests.post(f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent', timeout=60,
                    headers={'x-goog-api-key': GEMINI},
                    json={'contents': [{'parts': [{'text': prompt}]}], 'generationConfig': {'responseMimeType': 'application/json', 'temperature': 0.5}})
                if r.status_code == 429:
                    if 'per day' in r.text.lower() or 'PerDay' in r.text: break
                    time.sleep(15); continue
                if r.status_code != 200: break
                txt = ''.join(p.get('text', '') for p in r.json()['candidates'][0]['content']['parts'])
                j = json.loads(txt)
                if not j.get('fit'): return None
                line, subj = str(j['line']).strip(), str(j['subject']).strip()
                subj = re.sub(r'\s*[\u2013\u2014:]\s*', ', ', subj).strip(' ,')
                if re.search(r'\b(we|us|our)\b', subj, re.I): subj = ''
                line = line.translate({0x2010: '-', 0x2011: '-', 0x2012: '-', 0x2013: '-', 0x2014: ', ', 0x2018: "'", 0x2019: "'", 0x201c: '"', 0x201d: '"', 0xa0: ' '})
                if BANNED.search(line) or (subj and BANNED.search(subj)) or len(line) > 260 or not line: return None
                return line, subj
            except Exception as e:
                print('gemini err', model, e, flush=True); time.sleep(3)
    GEMINI_DEAD.append(1)
    return 'QUOTA'

def clean_name(n):
    n = re.sub(r'\s*\([^)]*\)', '', str(n))
    n = re.sub(r',?\s*\b(llc|pllc|p\.?c\.?|inc\.?|ltd|p\.?a\.?|corp)\b\.?', '', str(n), flags=re.I).strip(' ,.')
    return n.title() if n.isupper() else n
def plain_line(practice):
    return f"I came across {clean_name(practice)} while looking at mental health practices."

def site_text(url):
    if not url: return ''
    u = url if url.startswith('http') else 'https://' + url
    _, h = P.get(u)
    return re.sub(r'\s+', ' ', H.unescape(re.sub(r'<script.*?</script>|<style.*?</style>|<[^>]+>', ' ', h or '', flags=re.S)))

DONE_DOMAINS = set()   # practice domains already emailed (from the tracker), so no practice gets a second email at another address
def dom(e): return e.split('@', 1)[1].lower()
def sheet_leads(limit=150):
    # verified leads Hark's lead finder adds to the tracker as "Not sent"
    if not SHEET_URL: return []
    try:
        r = requests.post(SHEET_URL, json={'secret': SHEET_KEY, 'action': 'pull', 'limit': limit}, timeout=90)
        j = json.loads(r.text)
        rows = j if isinstance(j, list) else j['leads']
        if isinstance(j, dict): DONE_DOMAINS.update(d.lower() for d in j.get('done_domains', []))
    except Exception as e:
        print('sheet pull failed', repr(e)[:150], r.text[:80] if 'r' in dir() else '', flush=True); return []
    out = []
    for x in rows:
        em = str(x.get('email', '')).strip().lower()
        if not re.fullmatch(r'[\w.+%-]+@[\w-]+(\.[\w-]+)+', em) or hsh(em) in sent or dom(em) in DONE_DOMAINS: continue
        v = x.get('version') if x.get('version') in vers else 'C'
        pr = clean_name(x.get('practice', ''))
        g = str(x.get('greet') or 'Hi there').strip()
        if re.match(r'Hello .* team$', g): g = f'Hello {pr} team'
        out.append({'practice': pr, 'email': em, 'greet': g,
                    'version': v, 'line': '', 'subject': '', 'state': x.get('state', ''), 'site': x.get('site', ''),
                    'type': x.get('type', ''), 'contact': x.get('contact', ''), 'title': x.get('title', ''),
                    'row': x.get('row'), 'src': 'sheet'})
    print('sheet: pulled', len(rows), 'Not sent rows,', len(out), 'new to email', flush=True)
    return out

def personalize(lead):
    # sheet leads arrive without a personal line: write one from their site, or use the plain opener
    if lead.get('line'): return True
    w = groq_write(lead['practice'], lead.get('type') or 'mental health practice', site_text(lead.get('site')))
    if w == 'DEAD' or w == 'QUOTA' or w is None and not GROQ:
        lead['line'] = plain_line(lead['practice']); return True
    if w is None:
        if lead.get('src') == 'sheet': lead['line'] = plain_line(lead['practice']); return True   # human-verified lead: keep it
        return False
    lead['line'], s2 = w
    if s2: lead['subject'] = s2
    return True

# ---------- lead finder (practice's own website, published emails only) ----------
BADLOCAL = re.compile(r'schedul|appoint|record|roi|release|^hr|career|job|hiring|recruit|noreply|no-reply|donotreply|privacy|compliance|webmaster|marketing|press|media|news|referral|fax|pharm|lab|test|example|abuse|postmaster', re.I)
GOOD = ['billing', 'owner', 'manager', 'office', 'admin', 'practice', 'info', 'contact', 'hello', 'frontdesk', 'reception', 'intake', 'mail', 'team', 'clinic']
KIND = {'Psychiatry': 'B', 'PMHNP': 'C', 'Counseling practice': 'C', 'MH clinic': 'A', 'BH agency': 'A', 'Residential': 'A', 'SUD program': 'A'}

def pick_email(x):
    sd = re.sub(r'^www\.', '', re.sub(r'^https?://', '', x['site']).split('/')[0].lower())
    off = [w.lower() for w in re.findall(r'[A-Za-z]+', x['official'] or '') if len(w) > 2]
    best = None
    for e in x['emails']:
        loc, d = e.split('@', 1)
        if re.sub(r'^www\.', '', d) != sd or BADLOCAL.search(loc): continue
        if 'billing' in loc: rank, t = 0, 'billing'
        elif off and any(w in loc for w in off): rank, t = 1, 'owner'
        elif re.search(r'manager|office|admin|practice', loc): rank, t = 2, 'general'
        elif any(loc.startswith(g) for g in GOOD): rank, t = 3, 'general'
        else: continue
        if not best or rank < best[0]: best = (rank, e, t)
    return best

# ---------- NPI self-refresh: keeps adding new mental health orgs from the free NPI Registry API ----------
NPI_TAX = ['Counselor', 'Mental Health', 'Psychiatry', 'Behavioral Health', 'Psychiatric', 'Substance', 'Addiction']
NPI_OK = re.compile(r'psychiatr|mental health|counselor|behavioral health|substance|addiction|psych/mental', re.I)
US_STATES = 'AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC'.split()
def npi_type(t):
    t = t.lower()
    if 'residential' in t: return 'Residential'
    if 'substance' in t or 'addiction' in t: return 'SUD program'
    if 'nurse practitioner' in t: return 'PMHNP'
    if 'psychiatr' in t: return 'Psychiatry'
    if 'clinic' in t: return 'MH clinic'
    if 'behavioral' in t: return 'BH agency'
    return 'Counseling practice'
def npi_refresh(calls=None):
    """Each run walks a few more (state, taxonomy, page) slots of the NPI Registry and appends orgs not seen before.
    It cycles forever, so newly registered practices keep showing up."""
    calls = calls or int(os.environ.get('NPI_REFRESH_CALLS', 25))
    f = D + 'npi_targets.csv'; cf = D + 'npi_refresh.json'
    rows = list(csv.DictReader(open(f))); have = {r['npi'] for r in rows}; fields = list(rows[0].keys())
    cur = json.load(open(cf)) if os.path.exists(cf) else {'s': 0, 't': 0, 'skip': 0}
    try: done = set(json.load(open(D + 'cursor.json'))['done_npis'])
    except Exception: done = set()
    left = sum(1 for r in rows if r['npi'] not in done)
    if left > 15000 and time.time() - cur.get('last', 0) < 86400:     # plenty unchecked: top up at most once a day
        print('npi refresh: skipped,', left, 'practices still unchecked', flush=True); return
    cur['last'] = time.time()
    added = []
    for _ in range(calls):
        st, tx = US_STATES[cur['s'] % len(US_STATES)], NPI_TAX[cur['t'] % len(NPI_TAX)]
        try:
            r = requests.get('https://npiregistry.cms.hhs.gov/api/', timeout=30, params={'version': '2.1', 'enumeration_type': 'NPI-2',
                             'taxonomy_description': tx, 'state': st, 'limit': 200, 'skip': cur['skip']})
            res = r.json().get('results', []) if r.status_code == 200 else []
        except Exception: res = []
        for x in res:
            n = str(x.get('number')); bsc = x.get('basic', {})
            tax = next((t for t in x.get('taxonomies', []) if t.get('primary')), (x.get('taxonomies') or [{}])[0])
            if n in have or not NPI_OK.search(tax.get('desc') or '') or bsc.get('status', 'A') != 'A': continue
            a = next((a for a in x.get('addresses', []) if a.get('address_purpose') == 'LOCATION'), (x.get('addresses') or [{}])[0])
            if a.get('country_code', 'US') != 'US': continue
            have.add(n)
            added.append({'npi': n, 'org_name': bsc.get('organization_name', ''), 'state': a.get('state', ''), 'city': a.get('city', ''),
                          'address': a.get('address_1', ''), 'zip': (a.get('postal_code') or '')[:5], 'phone': a.get('telephone_number', ''),
                          'primary_taxonomy': tax.get('desc', ''),
                          'authorized_official': ' '.join(filter(None, [bsc.get('authorized_official_first_name'), bsc.get('authorized_official_last_name')])),
                          'official_title': (bsc.get('authorized_official_title_or_position') or '').lower(),
                          'official_phone': bsc.get('authorized_official_telephone_number', ''), 'type': npi_type(tax.get('desc') or '')})
        if len(res) == 200 and cur['skip'] < 1000: cur['skip'] += 200          # API allows skip up to 1000
        else:
            cur['skip'] = 0; cur['t'] += 1
            if cur['t'] % len(NPI_TAX) == 0: cur['s'] += 1
            if cur['s'] >= len(US_STATES) and cur['t'] % len(NPI_TAX) == 0: cur['s'] = 0; cur['loops'] = cur.get('loops', 0) + 1
    if added:
        with open(f, 'a', newline='') as fh:
            w = csv.DictWriter(fh, fieldnames=fields, extrasaction='ignore'); w.writerows(added)
    json.dump(cur, open(cf, 'w'))
    print('npi refresh: added', len(added), 'new orgs; at', US_STATES[cur['s'] % len(US_STATES)], NPI_TAX[cur['t'] % len(NPI_TAX)], 'loop', cur.get('loops', 0), flush=True)

def osm_rows(done):
    """OpenStreetMap list, refreshed weekly into data/osm_targets.csv."""
    f = D + 'osm_targets.csv'
    st = D + 'osm_stamp.txt'     # git checkout resets file times, so keep the fetch time in a file
    last = float(open(st).read().strip() or 0) if os.path.exists(st) else 0
    fresh = os.path.exists(f) and time.time() - last < 7 * 86400
    if not fresh:
        try:
            got = P.osm_fetch()
            if got:
                with open(f, 'w', newline='') as fh:
                    w = csv.DictWriter(fh, fieldnames=list(got[0].keys())); w.writeheader(); w.writerows(got)
                open(st, 'w').write(str(time.time()))
                print('osm: fetched', len(got), 'places', flush=True)
            else:
                open(st, 'w').write(str(time.time() - 6 * 86400)); print('osm: fetch failed, retry in a day', flush=True)
        except Exception as e:
            open(st, 'w').write(str(time.time() - 6 * 86400)); print('osm fetch failed', e, flush=True)
    if not os.path.exists(f): return []
    rows = [r for r in csv.DictReader(open(f)) if r['npi'] not in done and not P.BAD.search(r['org_name'])]
    print('osm: unchecked places left', len(rows), flush=True)
    return rows

def find_leads(n_orgs):
    cur = json.load(open(D + 'cursor.json'))
    rows = list(csv.DictReader(open(D + 'npi_targets.csv')))
    done = set(cur['done_npis'])
    rows = [r for r in rows if r['npi'] not in done and not P.BAD.search(r['org_name'])]
    osm = osm_rows(done)
    take = osm[:int(os.environ.get('OSM_PER_RUN', 80))]     # OSM rows know their site: no search needed
    states = sorted({r['state'] for r in rows}); by = {s: [r for r in rows if r['state'] == s] for s in states}
    sel, i = [], cur['state_idx']
    while len(sel) < n_orgs and any(by.values()):
        s = states[i % len(states)]; i += 1; sel += by[s][:3]; by[s] = by[s][3:]
    if len(rows) - len(sel) < 1500: alert(f'Lead list running low: about {len(rows) - len(sel)} NPI practices left to check. Add more to data/npi_targets.csv.')
    if not sel: alert('Lead list is empty. No new practices to check.'); return []
    sel = take + sel
    cur['state_idx'] = i % max(1, len(states))
    found, dead_sites = [], []
    ex = cf.ThreadPoolExecutor(40)
    futs = [ex.submit(P.probe, r) for r in sel]
    try:
      for f in cf.as_completed(futs, timeout=max(60, PROBE_CAP - (time.time() - T0))):   # cap the website checks so sending always gets its time
            try:
                x = f.result()
                if not x or x['flags']: continue
                b = pick_email(x)
                if not b or hsh(b[1]) in sent: continue
                _, html_ = P.get(x['site'])
                text = re.sub(r'\s+', ' ', H.unescape(re.sub(r'<script.*?</script>|<style.*?</style>|<[^>]+>', ' ', html_ or '', flags=re.S)))
                found.append((x, b, text))
            except Exception: pass
    except cf.TimeoutError: print('probe time cap reached, rest next run', flush=True)
    ex.shutdown(wait=False, cancel_futures=True)
    unfinished = {r['npi'] for r, f in zip(sel, futs) if not f.done()}
    leads, keep_for_later = [], set(unfinished)
    for k, (x, (_, email, t), text) in enumerate(found):
        if time.time() - T0 > WRITE_CAP:               # leave time for sending; finish the rest next run
            keep_for_later |= {y[0]['npi'] for y in found[k:]}; break
        w = groq_write(x['org'], x['type'], text)
        if w in ('DEAD', 'QUOTA'): w = (plain_line(x['org']), '')     # Groq out for today: plain opener, never lose the lead
        if not w: continue
        name = (x['official'] or '').split()
        greet = ('Hi ' + name[0].title()) if t in ('owner', 'billing') and name else 'Hi there'
        leads.append({'practice': x['org'].title(), 'email': email, 'greet': greet, 'version': KIND.get(x['type'], 'C'),
                      'line': w[0], 'subject': w[1], 'state': x['state'], 'site': x['site'], 'npi': x['npi'], 'type': x['type'],
                      'contact': (x['official'] or '').title(), 'title': x['title'] or ''})
    cur['done_npis'] += [r['npi'] for r in sel if r['npi'] not in keep_for_later]
    json.dump(cur, open(D + 'cursor.json', 'w'))
    print('probed', len(sel), 'sites with email', len(found), 'new leads', len(leads), 'web searches yahoo/tavily/jina/bing/ddg/groq', P.YSEARCH['queries'], P.TSEARCH['queries'], P.JSEARCH['queries'], P.BSEARCH['queries'], P.DSEARCH['queries'], P.SEARCH['queries'], 'domains found', P.SEARCH['hits'], 'search quota hit' if P.SEARCH['limited'] else '', flush=True)
    print('hits by source', P.SRC_HITS, 'keyed queries', {k:v['queries'] for k,v in P.KSEARCH.items()}, 'dead', [n for n,s in (('yahoo',P.YSEARCH),('bing',P.BSEARCH),('ddg',P.DSEARCH),('tavily',P.TSEARCH),('jina',P.JSEARCH),('gemini',P.GSEARCH))+tuple(P.KSEARCH.items()) if s.get('dead')], flush=True)
    return leads

# ---------- Gmail sync: never email anyone already emailed from this inbox (drip, manual, or bot) ----------
SENT_FOLDERS = ['"[Gmail]/Sent Mail"', '"[Google Mail]/Sent Mail"']
def gmail_sync():
    seen_b = set(open(D + 'bounces_seen.txt').read().split()) if os.path.exists(D + 'bounces_seen.txt') else set()
    try:
        M = imaplib.IMAP4_SSL('imap.gmail.com', 993, timeout=60); M.login(FROM, APP_PW)
    except Exception as e:
        print('imap login failed', e, flush=True); return None
    since = (datetime.date.today() - datetime.timedelta(days=4)).strftime('%d-%b-%Y')
    added = 0
    for box in SENT_FOLDERS:
        try:
            if M.select(box, readonly=True)[0] != 'OK': continue
            _, ids = M.search(None, 'SINCE', since)
            ids = ids[0].split()
            for i in range(0, len(ids), 200):
                _, data = M.fetch(b','.join(ids[i:i + 200]), '(BODY.PEEK[HEADER.FIELDS (TO CC)])')
                for part in data:
                    if isinstance(part, tuple):
                        for a in re.findall(r'[\w.+%-]+@[\w.-]+\.\w+', part[1].decode('utf-8', 'ignore')):
                            h = hsh(a)
                            if h not in sent: sent.add(h); added += 1
            break
        except Exception as e: print('sent sync err', e, flush=True)
    bounced = []
    try:
        M.select('INBOX', readonly=True)
        _, ids = M.search(None, 'SINCE', since, 'FROM', 'mailer-daemon')
        for i in ids[0].split():
            if i.decode() in seen_b: continue
            _, data = M.fetch(i, '(BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0.4000>)')
            txt = b' '.join(p[1] for p in data if isinstance(p, tuple)).decode('utf-8', 'ignore')
            m = re.search(r'X-Failed-Recipients:\s*([^\s,]+)', txt, re.I) or re.search(r"wasn't delivered to\s+([\w.+%-]+@[\w.-]+)", txt) \
                or re.search(r'Original-Recipient:.*?;\s*([\w.+%-]+@[\w.-]+)', txt, re.I)
            if m: bounced.append(m.group(1).lower())
            seen_b.add(i.decode())
    except Exception as e: print('bounce scan err', e, flush=True)
    try: M.logout()
    except Exception: pass
    open(D + 'bounces_seen.txt', 'w').write('\n'.join(sorted(seen_b)) + '\n')
    print('gmail sync: added', added, 'already-emailed addresses; bounces', len(bounced), flush=True)
    return bounced

# ---------- send ----------
def has_mx(dom):
    try:
        for t in ('MX', 'A'):
            j = requests.get(f'https://dns.google/resolve?name={dom}&type={t}', timeout=10).json()
            if j.get('Answer'): return True
        return False
    except Exception: return True

def add_workdays(d, n=5):
    while n:
        d += datetime.timedelta(days=1)
        if d.weekday() < 5: n -= 1
    return d

def log_sheet(rec):
    if not SHEET_URL: return
    for _ in range(3):
        try:
            r = requests.post(SHEET_URL, json={**rec, 'secret': SHEET_KEY}, timeout=30)
            if r.text.strip() == 'ok': return
            if r.text.strip() == 'rowmismatch': rec = {**rec, 'row': ''}; continue
            if r.text.strip() == 'no': print('sheet: secret mismatch, check SHEET_SECRET', flush=True); return
        except Exception as e: print('sheet err', e, flush=True)
        time.sleep(5)

class AuthDead(Exception): pass
def smtp_open():
    for k in range(4):
        try:
            s = smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=60); s.login(FROM, APP_PW); return s
        except smtplib.SMTPAuthenticationError as e:
            raise AuthDead(str(e))
        except Exception as e:
            print('smtp connect retry', k, e, flush=True); time.sleep(20 * (k + 1))
    return None

def smtp_check():
    try: s = smtp_open(); s.quit(); return True
    except Exception as e: print('smtp check failed', e, flush=True); return False

queue = [json.loads(l) for l in open(D + 'queue.jsonl') if l.strip()] if os.path.exists(D + 'queue.jsonl') else []

def main():
    global queue
    if not APP_PW: alert('GMAIL_APP_PASSWORD secret is missing.'); return
    bounced = sorted(set(gmail_sync() or []))
    today = datetime.datetime.now(PK).date()
    for b in (bounced or []):
        sent.add(hsh(b))
        log_sheet({'date': today.isoformat(), 'practice': '(bounce)', 'email': b, 'version': '', 'subject': 'Bounced - address does not exist',
                   'status': 'Bounced', 'followup': '', 'source': 'bot'})
    queue = [q for q in queue if q.get('email') and q.get('version') in vers and hsh(q['email']) not in sent]
    save_state()
    if not allowed and not FIND_ONLY: return
    # both sources every run: the bot's own finder (NPI list + web) keeps its queue topped up,
    # and the verified "Not sent" rows in the tracker are pulled fresh each run (never stored, so nothing goes stale)
    try: npi_refresh()
    except Exception as e: print('npi refresh failed', repr(e)[:150], flush=True)
    if (FIND_ONLY and len(queue) < int(os.environ.get('QUEUE_MAX', 1500))) or len(queue) < 150 or os.environ.get('FORCE_PROBE'):   # finder stops topping up once a big backlog is banked
        try: queue = find_leads(int(os.environ.get('FORCE_PROBE') or os.environ.get('PROBE_N', 250))) + queue
        except Exception as e: alert('Lead finder crashed: ' + repr(e)[:200]); traceback.print_exc()
        save_state()
    if FIND_ONLY:
        print('find-only run done: own queue now', len(queue), flush=True); return
    sl = sheet_leads()
    seen_e = set(); mixed = []
    for i in range(max(len(sl), len(queue))):          # alternate: one sheet lead, one own lead
        for L in (sl[i:i + 1] + queue[i:i + 1]):
            if L['email'].lower() not in seen_e: seen_e.add(L['email'].lower()); mixed.append(L)
    print('leads ready this run:', len(mixed), '(sheet', len(sl), '+ own queue', len(queue), ')', flush=True)
    if not mixed: alert('No leads ready: the sheet has no Not sent rows and the finder found none.'); return
    own = {id(q) for q in queue}
    if DRY:
        k = 0
        for lead in mixed[:8]:
            if not personalize(lead): print('DRY not a fit', lead['email'], flush=True); continue
            subj, body = build(lead); k += 1
            print('DRY would send', lead.get('src', 'own'), lead['email'], '|', subj, '|', body.split('\n\n')[1][:160], flush=True)
        print('DRY ok: smtp check', 'yes' if smtp_check() else 'NO', '| leads ready', len(mixed), flush=True)
        return
    try: s = smtp_open()
    except AuthDead as e:
        alert('Gmail refused the app password (password changed or 2-Step turned off). Make a new app password and update GMAIL_APP_PASSWORD.'); return
    if not s: alert('Could not reach Gmail SMTP after 4 tries; will retry next run.'); return
    n = 0; fails = 0
    def drop(L):
        if id(L) in own:
            try: queue.remove(L)
            except ValueError: pass
    while mixed and n < allowed:
        if time.time() - T0 > BUDGET: print('time budget reached, rest next run', flush=True); break
        lead = mixed[0]
        if hsh(lead['email']) in sent or dom(lead['email']) in DONE_DOMAINS or not has_mx(dom(lead['email'])):
            mixed.pop(0); drop(lead); continue
        if not personalize(lead):
            print('not a fit, skipped', lead['email'], flush=True); mixed.pop(0); drop(lead); continue
        try: subj, body = build(lead)
        except Exception as e:
            print('build fail', lead.get('email'), e, flush=True); mixed.pop(0); drop(lead); continue
        m = EmailMessage(); m['From'] = f'Usama Zahoor <{FROM}>'; m['To'] = lead['email']; m['Subject'] = subj; m.set_content(body)
        try:
            s.send_message(m)
        except smtplib.SMTPRecipientsRefused as e:
            print('REFUSED', lead['email'], e, flush=True); mixed.pop(0); drop(lead); sent.add(hsh(lead['email'])); save_state(); continue
        except (smtplib.SMTPServerDisconnected, smtplib.SMTPSenderRefused, smtplib.SMTPDataError, OSError, smtplib.SMTPException) as e:
            txt = str(e).lower(); print('SEND FAIL', lead['email'], e, flush=True)
            if any(k in txt for k in ('limit', 'quota', '5.4.5', '4.7.0', 'rate', 'too many', 'suspicious', 'blocked')):
                alert('Gmail sending limit or block hit: ' + str(e)[:150] + '. Bot stops for this window and resumes next window.')
                stats[win] = DAILY_CAP; break           # stop for the rest of this window
            fails += 1
            if fails >= 4: alert('Gmail kept failing this run: ' + str(e)[:150]); break
            try: s.quit()
            except Exception: pass
            try: s = smtp_open()
            except AuthDead: alert('Gmail refused the app password mid-run. Update GMAIL_APP_PASSWORD.'); break
            if not s: break
            continue
        mixed.pop(0); drop(lead); fails = 0
        sent.add(hsh(lead['email'])); n += 1
        if not re.match(r'(gmail|yahoo|hotmail|outlook|aol|icloud)\.', dom(lead['email'])): DONE_DOMAINS.add(dom(lead['email']))
        stats[win] = done_today + n
        save_state()
        log_sheet({'date': today.isoformat(), 'practice': lead['practice'], 'email': lead['email'], 'state': lead.get('state', ''),
                   'type': lead.get('type', ''), 'site': lead.get('site', ''), 'version': lead['version'], 'subject': subj,
                   'status': 'Sent', 'followup': add_workdays(today).isoformat(), 'contact': lead.get('contact', ''),
                   'title': lead.get('title', ''), 'greet': (lead.get('greet') or 'Hi there'), 'npi': lead.get('npi', ''),
                   'source': 'bot', 'row': lead.get('row') or ''})
        print('sent', n, lead.get('src', 'own'), lead['email'], flush=True)
        if n < allowed and mixed: time.sleep(random.randint(*GAP))
    try: s.quit()
    except Exception: pass
    print('DONE sent', n, flush=True)

try:
    main()
except Exception as e:
    traceback.print_exc(); alert('Bot crashed: ' + repr(e)[:200])
finally:
    try: save_state()
    except Exception as e: print('save failed', e)
# fail the GitHub run only for problems that need a person, so GitHub emails you
sys.exit(1 if any(k in ' '.join(FATAL) for k in ('app password', 'Groq key', 'missing', 'empty', 'crashed')) else 0)
