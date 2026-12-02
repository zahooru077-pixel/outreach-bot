import csv, re, json, sys, random, concurrent.futures as cf, requests, urllib3, html as H
urllib3.disable_warnings()
BASE=''
UA={'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36'}
PRI=['Psychiatry','PMHNP','SUD program','BH agency','MH clinic','Residential','Counseling practice']
BAD=re.compile(r'hospital|university|college|county|state of|department|dept|city of|government|veterans|\bva\b|kaiser|sutter|dignity|banner|adventhealth|baycare|lifestance|thriveworks|acadia|uhs|universal health|centerstone|aspire|talkiatry|cerebral|brightside|mindpath|headway|alma|rula|tenet|hca|greenbrook|success tms|mindful health solutions|amen clinic|newport|ascend|sondermind|lifestance|geode|refresh mental|foresight|mindpath|ellie mental|charlie health|rogers behavioral|baptist|methodist|mayo|cleveland clinic|school|district|tribe|tribal|indian health|corrections|sheriff|jail|prison|health system|medical center|regional', re.I)
STOP={'llc','pllc','pc','p','c','inc','incorporated','ltd','pa','md','m','d','corp','corporation','co','company','the','of','and','a','lcsw','lpc','phd','psyd','np','aprn','pmhnp','bc','dnp','msn','apc','pllc','llp','lmft','dba','services','service'}
def slugs(name):
    n=name.lower().replace('&',' and ')
    n=re.split(r'\bdba\b|\bd/b/a\b',n)[-1]
    w=[x for x in re.findall(r'[a-z0-9]+',n)]
    core=[x for x in w if x not in STOP]
    core2=[x for x in core if x!='and']
    out=[]
    for c in (core2,core,):
        if c: out+= [''.join(c), '-'.join(c)]
    if core2 and len(core2)>2: out.append(''.join(core2[:2]))
    seen=[];[seen.append(x) for x in out if x not in seen and len(x)>4]
    doms=[]
    for s in seen[:4]:
        for t in ('.com','.org','.net'): doms.append(s+t)
    return doms[:9], core2
EM=re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
JUNK=re.compile(r'sentry|wix|example|domain\.com|\.png|\.jpg|\.gif|\.webp|godaddy|squarespace|yourname|email@|name@|@2x|wordpress|schema|jquery|bootstrap',re.I)
def cfdecode(h):
    out=[]
    for e in re.findall(r'data-cfemail="([0-9a-f]+)"',h):
        k=int(e[:2],16); out.append(''.join(chr(int(e[i:i+2],16)^k) for i in range(2,len(e),2)))
    return out
def get(u):
    try:
        r=requests.get(u,headers=UA,timeout=10,verify=False,allow_redirects=True)
        if r.status_code<400 and 'text/html' in r.headers.get('content-type',''): return r.url, r.text[:200000]
    except Exception: pass
    return None,None
def emails(h):
    t=H.unescape(h)
    es=set(EM.findall(t))|set(cfdecode(h))
    return {e.strip('.').lower() for e in es if not JUNK.search(e) and len(e)<60}
def probe(row):
    doms,core=slugs(row['org_name'])
    phone=re.sub(r'\D','',row['phone'] or '')[-10:]
    for d in doms:
        u,h=get('https://'+d)
        if not h: u,h=get('http://www.'+d)
        if not h: continue
        txt=H.unescape(re.sub(r'<[^>]+>',' ',h)).lower()
        dig=re.sub(r'\D','',txt)
        toks=[c for c in core if len(c)>3]
        hit=sum(1 for c in toks if c in txt)
        ok_name = toks and hit>=max(1,len(toks)-1)
        ok_loc = (phone and phone in dig) or (row['city'].lower() in txt)
        health = re.search(r'psychiatr|mental|therap|counsel|behavioral|recovery|addiction|wellness',txt)
        if not (ok_name and health and (ok_loc)): continue
        found={}; pages=[u]
        links=re.findall(r'href="([^"#]+)"',h)
        cand=list(dict.fromkeys([l for l in links if re.search(r'contact|about|team|staff|location|billing|insurance',l,re.I)][:6]+['/contact','/contact-us'])) 
        for e in emails(h): found.setdefault(e,u)
        flags=set()
        for l in cand:
            lu=requests.compat.urljoin(u,l)
            if requests.compat.urlparse(lu).netloc.replace('www.','')!=requests.compat.urlparse(u).netloc.replace('www.',''): continue
            pu,ph=get(lu)
            if ph:
                for e in emails(ph): found.setdefault(e,pu)
                h+=ph
        low=H.unescape(h).lower()
        for k,pat in {'headway':r'headway','alma':r'helloalma|\balma\b','rula':r'\brula\b','selfpay':r'self[- ]pay only|do not accept insurance|does not accept insurance|not in[- ]network with any|out[- ]of[- ]network only|private pay only','inhouse':r'in-house billing|our billing team|billing department'}.items():
            if re.search(pat,low): flags.add(k)
        return {'npi':row['npi'],'org':row['org_name'],'state':row['state'],'city':row['city'],'type':row['type'],'site':u,'phone_match':bool(phone and phone in dig),'emails':found,'flags':sorted(flags),'official':row['authorized_official'],'title':row['official_title'],'phone':row['phone']}
    return None
