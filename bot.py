# Outreach bot for Usama Zahoor (medical billing / RCM, behavioral health).
# Runs on GitHub Actions. Each run: top up leads from the NPI list, write a personal line with Groq,
# send up to PER_RUN emails through Gmail, log each send to the tracker sheet.
# Sends only between 18:30 and 08:00 Lahore time, at most DAILY_CAP per window.
import os, re, json, csv, time, random, hashlib, smtplib, datetime, html as H, concurrent.futures as cf
from email.message import EmailMessage
import requests
import probe_lib as P

PER_RUN = int(os.environ.get('PER_RUN', 25))
DAILY_CAP = int(os.environ.get('DAILY_CAP', 400))
GAP = (45, 75)                      # seconds between emails
FROM = os.environ.get('GMAIL_USER', 'zahooru077@gmail.com')
APP_PW = os.environ['GMAIL_APP_PASSWORD']
GROQ = os.environ['GROQ_API_KEY']
SHEET_URL = os.environ.get('SHEET_WEBHOOK', '')
SHEET_KEY = os.environ.get('SHEET_SECRET', '')
PK = datetime.timezone(datetime.timedelta(hours=5))
D = 'data/'

def hsh(e): return hashlib.sha256(e.strip().lower().encode()).hexdigest()[:16]
sent = set(open(D + 'sent_hashes.txt').read().split())
stats = json.load(open(D + 'stats.json')) if os.path.exists(D + 'stats.json') else {}

# ---------- sending window ----------
now = datetime.datetime.now(PK)
start = now.replace(hour=18, minute=30, second=0, microsecond=0)
if now < start: start -= datetime.timedelta(days=1)
end = start + datetime.timedelta(hours=13.5)
win = start.date().isoformat()
done_today = stats.get(win, 0)
if now >= end or os.environ.get('FORCE_OFF'):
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

def build(lead):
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
{site_text[:3500]}

Return JSON only: {{"fit": true/false, "line": "...", "subject": "..."}}
fit=false if this is not an outpatient/residential mental health or addiction treatment provider that bills insurance, or if it is a hospital, school, government body, or a billing company.
line: one natural sentence (max 30 words) showing you looked at their site, e.g. "I came across X and saw that you offer ...". Plain, warm, specific. No praise words like amazing. No links, no prices, no word "free", no mention of location of the sender or remote work.
subject: max 9 words, clearly asks if they'd work with you on their billing, mentions the practice's short name. Not salesy."""
    for _ in range(3):
        try:
            r = requests.post('https://api.groq.com/openai/v1/chat/completions', timeout=60,
                headers={'Authorization': 'Bearer ' + GROQ},
                json={'model': 'openai/gpt-oss-120b', 'temperature': 0.5, 'response_format': {'type': 'json_object'},
                      'messages': [{'role': 'user', 'content': prompt}]})
            if r.status_code == 429: time.sleep(30); continue
            j = json.loads(r.json()['choices'][0]['message']['content'])
            if not j.get('fit'): return None
            line, subj = j['line'].strip(), j['subject'].strip()
            if BANNED.search(line) or BANNED.search(subj) or len(line) > 260: return None
            return line, subj
        except Exception as e:
            print('groq err', e, flush=True); time.sleep(5)
    return None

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

def find_leads(n_orgs):
    cur = json.load(open(D + 'cursor.json'))
    rows = list(csv.DictReader(open(D + 'npi_targets.csv')))
    done = set(cur['done_npis'])
    rows = [r for r in rows if r['npi'] not in done and not P.BAD.search(r['org_name'])]
    states = sorted({r['state'] for r in rows}); by = {s: [r for r in rows if r['state'] == s] for s in states}
    sel, i = [], cur['state_idx']
    while len(sel) < n_orgs and any(by.values()):
        s = states[i % len(states)]; i += 1; sel += by[s][:3]; by[s] = by[s][3:]
    cur['state_idx'] = i % max(1, len(states)); cur['done_npis'] += [r['npi'] for r in sel]
    json.dump(cur, open(D + 'cursor.json', 'w'))
    found = []
    with cf.ThreadPoolExecutor(30) as ex:
        for f in cf.as_completed([ex.submit(P.probe, r) for r in sel]):
            try:
                x = f.result()
                if not x or x['flags']: continue
                b = pick_email(x)
                if not b or hsh(b[1]) in sent: continue
                _, html_ = P.get(x['site'])
                text = re.sub(r'\s+', ' ', H.unescape(re.sub(r'<script.*?</script>|<style.*?</style>|<[^>]+>', ' ', html_ or '', flags=re.S)))
                found.append((x, b, text))
            except Exception: pass
    leads = []
    for x, (_, email, t), text in found:
        w = groq_write(x['org'], x['type'], text)
        if not w: continue
        name = (x['official'] or '').split()
        greet = ('Hi ' + name[0].title()) if t in ('owner', 'billing') and name else 'Hi there'
        leads.append({'practice': x['org'].title(), 'email': email, 'greet': greet, 'version': KIND.get(x['type'], 'C'),
                      'line': w[0], 'subject': w[1], 'state': x['state'], 'site': x['site']})
    print('probed', len(sel), 'sites with email', len(found), 'new leads', len(leads), flush=True)
    return leads

queue = [json.loads(l) for l in open(D + 'queue.jsonl')] if os.path.exists(D + 'queue.jsonl') else []
queue = [q for q in queue if hsh(q['email']) not in sent]
if len(queue) < 60:
    queue += find_leads(int(os.environ.get('PROBE_N', 150)))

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
    try: requests.post(SHEET_URL, json={**rec, 'secret': SHEET_KEY}, timeout=30)
    except Exception as e: print('sheet err', e, flush=True)

n = 0
if allowed:
    s = smtplib.SMTP_SSL('smtp.gmail.com', 465); s.login(FROM, APP_PW)
    while queue and n < allowed:
        lead = queue.pop(0)
        if hsh(lead['email']) in sent or not has_mx(lead['email'].split('@')[1]): continue
        subj, body = build(lead)
        m = EmailMessage(); m['From'] = f'Usama Zahoor <{FROM}>'; m['To'] = lead['email']; m['Subject'] = subj; m.set_content(body)
        try:
            s.send_message(m)
        except smtplib.SMTPException as e:
            print('SEND FAIL', lead['email'], e, flush=True)
            if any(k in str(e).lower() for k in ('limit', 'quota', 'rate', '550 5.4.5', '421')): print('STOP: Gmail limit'); break
            continue
        sent.add(hsh(lead['email'])); n += 1
        today = datetime.datetime.now(PK).date()
        log_sheet({'date': today.isoformat(), 'practice': lead['practice'], 'email': lead['email'], 'state': lead.get('state', ''),
                   'subject': subj, 'status': 'Sent', 'followup': add_workdays(today).isoformat(), 'source': 'bot'})
        print('sent', n, lead['email'], flush=True)
        if n < allowed: time.sleep(random.randint(*GAP))
    s.quit()

stats[win] = done_today + n
json.dump(dict(sorted(stats.items())[-14:]), open(D + 'stats.json', 'w'))
open(D + 'sent_hashes.txt', 'w').write('\n'.join(sorted(sent)) + '\n')
with open(D + 'queue.jsonl', 'w') as f:
    for q in queue: f.write(json.dumps(q) + '\n')
print('DONE sent', n)
