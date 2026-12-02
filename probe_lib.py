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

# ---------- web search fallback: when the name guess finds no site, ask Groq's web search for the practice's own domain ----------
import os, time as _t, urllib.parse as _U, threading
SKIP=re.compile(r'facebook|instagram|linkedin|twitter|x\.com|youtube|yelp|psychologytoday|healthgrades|zocdoc|webmd|vitals\.com|npi|opencorporates|bizapedia|mapquest|yellowpages|bbb\.org|indeed|glassdoor|wikipedia|doximity|sharecare|goodtherapy|therapyden|headway|helloalma|rula|growtherapy|zencare|\.gov$|findhelp|samhsa|betterhelp|talkspace|ratemds|lookup|directory',re.I)
SEARCH={'queries':0,'hits':0,'limited':False,'max':int(os.environ.get('SEARCH_MAX',25))}
# each model has its own daily allowance on Groq's free tier, so when one runs out the next one is used
SMODELS=[('groq/compound-mini',None),('openai/gpt-oss-20b',[{'type':'browser_search'}]),('groq/compound',None),('openai/gpt-oss-120b',[{'type':'browser_search'}])]
DEAD_MODELS=set()
_LOCK=threading.Lock()
_DLOCK=threading.Lock()
GSEARCH={'queries':0,'max':int(os.environ.get('GEMINI_MAX',25)),'dead':False}
DSEARCH={'queries':0,'max':int(os.environ.get('DDG_MAX',40)),'dead':False,'fails':0}
GMODELS=['gemini-3.5-flash-lite','gemini-flash-latest']
DOM_RE=re.compile(r'([a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|us|health|care|clinic|co|info|biz|life|center|services|io))\b')
def _prompt(row):
    return ('Search the web for the official website of this US mental health practice: "%s", %s, %s (phone %s). '
            'Reply with only its own website domain (like example.com). Not a directory, listing or social site. If you cannot find its own site, reply NONE.')%(row['org_name'],row['city'].title(),row['state'],row['phone'])
def _pick(txt):
    txt=(txt or '').strip().lower()
    if not txt or 'none' in txt[:6]: return None
    for m in DOM_RE.finditer(txt):
        d=m.group(1).replace('www.','')
        if not SKIP.search(d): return d
    return None

def gemini_domain(row):
    """Gemini free tier with Google Search grounding (about 500 searches a day)."""
    key=os.environ.get('GEMINI_API_KEY','')
    if not key or os.environ.get('GEMINI_SEARCH')!='1': return 'skip'   # free tier has no Google Search for new keys; turn on if billing is enabled
    with _LOCK:
        if GSEARCH['dead'] or GSEARCH['queries']>=GSEARCH['max']: return 'skip'
        GSEARCH['queries']+=1
    body={'contents':[{'parts':[{'text':_prompt(row)}]}],'tools':[{'google_search':{}}]}
    for model in GMODELS:
        for tries in range(2):
            try:
                r=requests.post('https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent'%model,
                                headers={'x-goog-api-key':key},json=body,timeout=60)
            except Exception: _t.sleep(3); continue
            if r.status_code==429:
                if 'per day' in r.text.lower() or 'PerDay' in r.text: break
                _t.sleep(15); continue
            if r.status_code!=200: break
            try:
                parts=r.json()['candidates'][0]['content']['parts']
                txt=' '.join(p.get('text','') for p in parts)
            except Exception: return None
            return _pick(txt)
    with _LOCK: GSEARCH['dead']=True
    return 'skip'

def ddg_domain(row):
    """Free DuckDuckGo HTML search, no key. Takes the first result that is not a directory."""
    with _LOCK:
        if DSEARCH['dead'] or DSEARCH['queries']>=DSEARCH['max']: return 'skip'
        DSEARCH['queries']+=1
    q='"%s" %s %s'%(row['org_name'],row['city'].title(),row['state'])
    with _DLOCK:   # one DuckDuckGo request at a time, spaced out, so it doesn't block us
      _t.sleep(2)
      try:
        r=requests.post('https://html.duckduckgo.com/html/',data={'q':q},timeout=25,
                        headers={'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36'})
      except Exception: r=None
    if r is None or r.status_code!=200 or 'result__a' not in r.text:
        with _LOCK:
            DSEARCH['fails']+=1
            if DSEARCH['fails']>=4: DSEARCH['dead']=True
        return 'skip'
    for href in re.findall(r'class="result__a"[^>]*href="([^"]+)"',r.text)[:6]:
        href=H.unescape(href)
        m=re.search(r'uddg=([^&]+)',href)
        if m: href=_U.unquote(m.group(1))
        host=_U.urlparse(href).netloc.lower().replace('www.','')
        if host and not SKIP.search(host) and not host.endswith('.gov'): return host
    return None

def groq_domain(row):
    key=os.environ.get('GROQ_API_KEY','')
    with _LOCK:
        if SEARCH['limited'] or SEARCH['queries']>=SEARCH['max']: return 'skip'
        SEARCH['queries']+=1
    r=None
    for model,tools in SMODELS:
        if model in DEAD_MODELS: continue
        body={'model':model,'max_tokens':800,'messages':[{'role':'user','content':_prompt(row)}]}
        if tools: body['tools']=tools
        for tries in range(3):
            try:
                r=requests.post('https://api.groq.com/openai/v1/chat/completions',headers={'Authorization':'Bearer '+key} if key else {},json=body,timeout=60)
            except Exception: r=None; _t.sleep(5); continue
            if r.status_code==429:
                w=float(r.headers.get('retry-after') or 20)
                if w>90 or 'per day' in r.text.lower(): DEAD_MODELS.add(model); r=None; break
                _t.sleep(w+1); continue
            break
        if r is not None and r.status_code==200: break
        if r is not None and r.status_code in (400,404): DEAD_MODELS.add(model)
        r=None
    if r is None:
        if len(DEAD_MODELS)>=len(SMODELS): SEARCH['limited']=True
        return 'skip'
    return _pick(r.json()['choices'][0]['message'].get('content'))

BSEARCH={'queries':0,'max':int(os.environ.get('BING_MAX',60)),'dead':False,'fails':0}
_BLOCK=threading.Lock()
def bing_domain(row):
    """Free Bing results page, no key (works from US servers like GitHub's)."""
    with _LOCK:
        if BSEARCH['dead'] or BSEARCH['queries']>=BSEARCH['max']: return 'skip'
        BSEARCH['queries']+=1
    q='%s %s %s'%(row['org_name'],row['city'].title(),row['state'])
    with _BLOCK:
        _t.sleep(1.5)
        try:
            r=requests.get('https://www.bing.com/search',params={'q':q,'cc':'US','mkt':'en-US','setlang':'en-US'},timeout=25,
                           headers={'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36','Accept-Language':'en-US,en;q=0.9'})
        except Exception: r=None
    if r is None or r.status_code!=200 or 'b_algo' not in r.text:
        with _LOCK:
            BSEARCH['fails']+=1
            if BSEARCH['fails']>=4: BSEARCH['dead']=True
        return 'skip'
    core=[c for c in slugs(row['org_name'])[1] if len(c)>3]
    for c in re.findall(r'<cite>([^<]+)',r.text)[:8]:
        host=_U.urlparse(H.unescape(c).split(' ')[0]).netloc.lower().replace('www.','')
        if not host or SKIP.search(host) or host.endswith('.gov'): continue
        if core and not any(k[:5] in host.replace('-','') for k in core): continue   # domain should look like the practice name
        return host
    return None

TSEARCH={'queries':0,'max':int(os.environ.get('TAVILY_MAX',30)),'dead':False}
JSEARCH={'queries':0,'max':int(os.environ.get('JINA_MAX',30)),'dead':False}
def _best_host(urls,row):
    core=[c for c in slugs(row['org_name'])[1] if len(c)>3]
    hosts=[]
    for u in urls:
        h=_U.urlparse(u).netloc.lower().replace('www.','')
        if h and not SKIP.search(h) and not h.endswith('.gov') and not re.search(r'npi|sobernation|lifestance|rehab|treatment-?centers|addictioncenter',h): hosts.append(h)
    for h in hosts:
        if core and any(k[:5] in h.replace('-','') for k in core): return h
    return None

def tavily_domain(row):
    """Tavily free plan: 1,000 searches a month."""
    key=os.environ.get('TAVILY_API_KEY','')
    if not key: return 'skip'
    with _LOCK:
        if TSEARCH['dead'] or TSEARCH['queries']>=TSEARCH['max']: return 'skip'
        TSEARCH['queries']+=1
    try:
        r=requests.post('https://api.tavily.com/search',headers={'Authorization':'Bearer '+key},timeout=30,
                        json={'query':'%s %s %s'%(row['org_name'],row['city'].title(),row['state']),'max_results':8,'search_depth':'basic'})
    except Exception: return None
    if r.status_code in (401,403,429,432,433):
        with _LOCK: TSEARCH['dead']=True
        return 'skip'
    if r.status_code!=200: return None
    return _best_host([x.get('url','') for x in r.json().get('results',[])],row)

def jina_domain(row):
    """Jina search: free token allowance."""
    key=os.environ.get('JINA_API_KEY','')
    if not key: return 'skip'
    with _LOCK:
        if JSEARCH['dead'] or JSEARCH['queries']>=JSEARCH['max']: return 'skip'
        JSEARCH['queries']+=1
    try:
        r=requests.get('https://s.jina.ai/',params={'q':'%s %s %s'%(row['org_name'],row['city'].title(),row['state'])},timeout=40,
                       headers={'Authorization':'Bearer '+key,'Accept':'application/json','X-Respond-With':'no-content'})
    except Exception: return None
    if r.status_code in (401,402,403,429):
        with _LOCK: JSEARCH['dead']=True
        return 'skip'
    if r.status_code!=200: return None
    try: data=r.json().get('data') or []
    except Exception: return None
    return _best_host([x.get('url','') for x in data],row)

YSEARCH={'queries':0,'max':int(os.environ.get('YAHOO_MAX',400)),'dead':False,'fails':0}
_YLOCK=threading.Lock()
_YS=requests.Session(); _YS.headers.update({'User-Agent':'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36','Accept-Language':'en-US,en;q=0.9'})
def yahoo_domain(row):
    """Free Yahoo results page, no key, no monthly quota."""
    with _LOCK:
        if YSEARCH['dead'] or YSEARCH['queries']>=YSEARCH['max']: return 'skip'
        YSEARCH['queries']+=1
    q='%s %s %s'%(row['org_name'],row['city'].title(),row['state'])
    r=None
    with _YLOCK:     # one request at a time, spaced out; on a rate-limit, cool down and try again
        for wait in (0, 45, 90):
            if wait: _t.sleep(wait)
            _t.sleep(float(os.environ.get('YAHOO_GAP', 4)))
            try: r=_YS.get('https://search.yahoo.com/search',params={'p':q},timeout=25)
            except Exception: r=None
            if r is not None and r.status_code==200 and 'href' in r.text: break
    if r is None or r.status_code!=200 or 'href' not in r.text:
        with _LOCK:
            YSEARCH['fails']+=1
            if YSEARCH['fails']>=3: YSEARCH['dead']=True
        return 'skip'
    urls=[]
    for h in re.findall(r'href="(https?://[^"]+)"',r.text):
        h=H.unescape(h); m=re.search(r'/RU=([^/]+)/',h)
        if m: h=_U.unquote(m.group(1))
        if not re.search(r'yahoo\.|yimg\.|bing\.|microsoft\.',h): urls.append(h)
    return _best_host(urls[:15],row)

# ---------- keyed search APIs (free tiers); each runs only when its key is set ----------
KSEARCH={k:{'queries':0,'max':int(os.environ.get(k.upper()+'_MAX',m)),'dead':False} for k,m in (('serper',12),('serpapi',3),('exa',12),('langsearch',300))}
def _keyed(name,row):
    ev={'serper':'SERPER_API_KEY','serpapi':'SERPAPI_KEY','exa':'EXA_API_KEY','langsearch':'LANGSEARCH_API_KEY'}[name]
    keys=[k for k in (os.environ.get(ev,''),os.environ.get(ev+'_2',''),os.environ.get(ev+'_3','')) if k]   # backup accounts: used when the first runs out
    st=KSEARCH[name]
    if not keys: return 'skip'
    with _LOCK:
        ki=st.setdefault('ki',0)
        if st['dead'] or ki>=len(keys) or st['queries']>=st['max']: return 'skip'
        st['queries']+=1
    key=keys[ki]
    q='%s %s %s'%(row['org_name'],row['city'].title(),row['state'])
    try:
        if name=='serper':
            r=requests.post('https://google.serper.dev/search',headers={'X-API-KEY':key,'Content-Type':'application/json'},json={'q':q,'gl':'us','num':10},timeout=30)
            get=lambda j:[x.get('link','') for x in j.get('organic',[])]
        elif name=='serpapi':
            r=requests.get('https://serpapi.com/search.json',params={'engine':'google','q':q,'gl':'us','api_key':key},timeout=40)
            get=lambda j:[x.get('link','') for x in j.get('organic_results',[])]
        elif name=='exa':
            r=requests.post('https://api.exa.ai/search',headers={'x-api-key':key,'Content-Type':'application/json'},json={'query':q,'numResults':8,'type':'keyword'},timeout=30)
            get=lambda j:[x.get('url','') for x in j.get('results',[])]
        else:
            r=requests.post('https://api.langsearch.com/v1/web-search',headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'},json={'query':q,'count':8},timeout=30)
            get=lambda j:[x.get('url','') for x in ((j.get('data') or {}).get('webPages') or {}).get('value',[])]
    except Exception: return None
    if r.status_code in (401,402,403,429,432) or (r.status_code==400 and 'credit' in r.text.lower()):
        with _LOCK:
            if st.get('ki',0)==ki: st['ki']=ki+1      # this key is spent or refused: move to the next account's key
            if st['ki']>=len(keys): st['dead']=True
        print('search %s key#%d refused (%s), next key'%(name,ki+1,r.status_code))
        return 'skip'
    if r.status_code!=200: return None
    try: return _best_host(get(r.json()),row)
    except Exception: return None
def serper_domain(row): return _keyed('serper',row)
def serpapi_domain(row): return _keyed('serpapi',row)
def exa_domain(row): return _keyed('exa',row)
def langsearch_domain(row): return _keyed('langsearch',row)

SRC_HITS={}
def search_domain(row):
    """Try every search source in turn: Gemini (Google), then DuckDuckGo, then Groq. 'skip' means that source is out for now."""
    for fn in (gemini_domain, yahoo_domain, bing_domain, ddg_domain, langsearch_domain, serper_domain, exa_domain, tavily_domain, jina_domain, serpapi_domain, groq_domain):   # free no-quota sources first, saving the monthly quotas
        d=fn(row)
        if d=='skip': continue
        if d:
            with _LOCK:
                SEARCH['hits']+=1
                _s=fn.__name__.split('_')[0]; SRC_HITS[_s]=SRC_HITS.get(_s,0)+1
            row['_src']=_s
            return d
        # source answered "not found": still let the next source try once
    with _LOCK:
        if (TSEARCH['dead'] or TSEARCH['queries']>=TSEARCH['max'] or not os.environ.get('TAVILY_API_KEY')) and (JSEARCH['dead'] or JSEARCH['queries']>=JSEARCH['max'] or not os.environ.get('JINA_API_KEY')) and (BSEARCH['dead'] or BSEARCH['queries']>=BSEARCH['max']) and (GSEARCH['dead'] or GSEARCH['queries']>=GSEARCH['max'] or os.environ.get('GEMINI_SEARCH')!='1') and (DSEARCH['dead'] or DSEARCH['queries']>=DSEARCH['max']) and (SEARCH['limited'] or SEARCH['queries']>=SEARCH['max']) and (YSEARCH['dead'] or YSEARCH['queries']>=YSEARCH['max']) and all(v['dead'] or v['queries']>=v['max'] for v in KSEARCH.values()):
            SEARCH['limited']=True
    return None

# ---------- OpenStreetMap: US therapy/counseling/psychiatry places that list their own website (free, no key) ----------
OSM_URLS=['https://overpass-api.de/api/interpreter','https://overpass.kumi.systems/api/interpreter','https://overpass.private.coffee/api/interpreter']
OSM_Q='[out:json][timeout:170];area["ISO3166-1"="US"][admin_level=2]->.us;(nwr["healthcare"~"psychotherapist|counselling|psychiatrist|rehabilitation"]["website"](area.us);nwr["healthcare:speciality"~"psychiatry|psychotherapy|addiction"]["website"](area.us););out tags center;'
OSM_TYPE={'psychiatrist':'Psychiatry','psychotherapist':'Counseling practice','counselling':'Counseling practice','rehabilitation':'SUD program'}
def osm_fetch():
    for u in OSM_URLS:
        try:
            r=requests.post(u,data={'data':OSM_Q},timeout=200,headers={'User-Agent':'outreach-bot/1.0'})
            if r.status_code==200: break
        except Exception: r=None
    else: return []
    out=[]
    for e in r.json().get('elements',[]):
        t=e.get('tags',{}); w=t.get('website') or t.get('contact:website') or ''
        d=_U.urlparse(w if '://' in w else 'https://'+w).netloc.lower().replace('www.','')
        if not d or SKIP.search(d) or not t.get('name'): continue
        out.append({'npi':'osm:%s%s'%(e['type'][0],e['id']),'org_name':t['name'],'city':(t.get('addr:city') or '').upper(),'state':t.get('addr:state') or '',
                    'phone':t.get('phone') or t.get('contact:phone') or '','type':OSM_TYPE.get(t.get('healthcare'),'Counseling practice'),
                    'authorized_official':'','official_title':'','site':d,'email':t.get('email') or t.get('contact:email') or ''})
    return out

def probe(row, use_search=True):
    doms,core=slugs(row['org_name'])
    if row.get('site'): doms=[row['site']]+[d for d in doms if d!=row['site']]   # OSM rows already know their website
    tried=set()
    for attempt in (0,1):
        if attempt==1:
            if not use_search: return None
            d=search_domain(row)
            if not d or d in tried: return None
            doms=[d]
        r=_probe_doms(row,doms,core,tried)
        if r: r['via']='search' if attempt else 'guess'; return r
    return None

def _probe_doms(row,doms,core,tried):
    phone=re.sub(r'\D','',row['phone'] or '')[-10:]
    for d in doms:
        tried.add(d)
        u,h=get('https://'+d)
        if not h: u,h=get('http://www.'+d)
        if not h: continue
        txt=H.unescape(re.sub(r'<[^>]+>',' ',h)).lower()
        dig=re.sub(r'\D','',txt)
        toks=[c for c in core if len(c)>3]
        hit=sum(1 for c in toks if c in txt)
        ok_name = bool(toks) and hit>=max(1,len(toks)-1)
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
