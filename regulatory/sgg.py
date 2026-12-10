"""Public SGG catalogue as observed in the official HTML, GET only.
No login, JS execution, guessed document paths or retry on refusal.
"""
import json
import re
import ssl
import time
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from urllib.request import Request
from urllib.parse import urlsplit, urljoin
from .collector import PinnedHTTPS, checked_url, validate_content, MAX_BYTES

HOST = 'www.sgg.gov.ma'
ENDPOINT = 'https://' + HOST + '/DesktopModules/MVC/TableListBO/BO/AjaxMethod'
MODULES = {'SGG': {(2873,775), (3076,797)}, 'SGG-AR': {(3110,847), (3111,847)}}

class Token(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tokens = []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'input' and a.get('name') == '__RequestVerificationToken':
            self.tokens.append(a.get('value',''))

def page_parameters(data, sid):
    html = data.decode('utf-8', 'replace')
    token = Token(); token.feed(html)
    if len(token.tokens) != 1 or not re.fullmatch(r'[A-Za-z0-9_\-=+/]{16,512}', token.tokens[0]):
        raise ValueError('SGG: jeton public absent ou format inattendu')
    pairs = {(int(a),int(b)) for a,b in re.findall(r'var\s+ModuleId\s*=\s*(\d+)\s*;\s*var\s+TabId\s*=\s*(\d+)\s*;',html)}
    if pairs != MODULES[sid] or 'DesktopModules/MVC/TableListBO/BO/AjaxMethod' not in html:
        raise ValueError('SGG: structure du catalogue modifiee')
    return token.tokens[0], sorted(pairs)

class CookieResponse:
    def __init__(self, headers): self.headers = headers
    def info(self): return self.headers

class PublicSession:
    def __init__(self): self.cookies = CookieJar()
    def get(self, url, extra=None, expected='index'):
        url = checked_url(url, {HOST})
        p = urlsplit(url)
        req = Request(url, headers={'User-Agent':'LACOMPTA-RegulatoryWatch/1.0','Accept-Encoding':'identity','Accept':'application/json' if expected=='json' else 'text/html', **(extra or {})})
        self.cookies.add_cookie_header(req)
        deadline = time.monotonic()+90
        conn = PinnedHTTPS(HOST,443,timeout=15,context=ssl.create_default_context())
        try:
            conn.request('GET',p.path+('?' + p.query if p.query else ''),headers=dict(req.header_items()))
            r=conn.getresponse()
            if r.status != 200:
                raise ValueError(f'SGG: HTTP {r.status}; aucun contournement')
            if r.getheader('Content-Encoding','identity').lower() != 'identity':
                raise ValueError('SGG: encodage non pris en charge')
            length = r.getheader('Content-Length')
            if length is not None and not 0 < int(length) <= MAX_BYTES:
                raise ValueError('SGG: longueur invalide')
            data=bytearray()
            while True:
                if time.monotonic() >= deadline: raise TimeoutError('SGG: delai depasse')
                block=r.read1(65536)
                if not block: break
                data.extend(block)
                if len(data)>MAX_BYTES: raise ValueError('SGG: taille maximale')
            if not data or (length is not None and int(length)!=len(data)):
                raise ValueError('SGG: reponse incomplete')
            mime=r.getheader('Content-Type','').split(';')[0].strip().lower()
            if expected=='index':
                validate_content(bytes(data),mime,'index')
                if mime not in ('text/html','application/xhtml+xml'): raise ValueError('SGG: HTML attendu')
            elif mime not in ('application/json','text/json'):
                raise ValueError('SGG: JSON attendu')
            self.cookies.extract_cookies(CookieResponse(r.headers),req)
            return bytes(data)
        finally:
            conn.close()

def parse_rows(data):
    rows=json.loads(data)
    if not isinstance(rows,list) or not rows or len(rows)>30000:
        raise ValueError('SGG: liste JSON absente ou hors limite')
    links=set()
    for row in rows:
        if not isinstance(row,dict) or not isinstance(row.get('BoUrl'),str):
            raise ValueError('SGG: structure BoUrl inattendue')
        raw=row['BoUrl']
        if raw.startswith('http://'+HOST+'/BO/'):
            raw='https://'+raw[7:]
        link=checked_url(urljoin('https://'+HOST+'/',raw),{HOST})
        p=urlsplit(link)
        m=re.fullmatch(r'/BO/(?:FR|AR)/\d+/(\d{4})/[^/]+\.pdf',p.path,re.I)
        if not m or p.query: raise ValueError('SGG: chemin documentaire inattendu')
        # Scope: periods covered by the application, not legal effective dates.
        if int(m[1]) >= 2025: links.add(link)
    if not links or len(links)>2000: raise ValueError('SGG: couverture 2025+ vide ou trop large')
    return links

def collect(source, session=None):
    session=session or PublicSession()
    url=source['url']; data=session.get(url)
    token,pairs=page_parameters(data,source['id'])
    links=set()
    for module,tab in pairs:
        response=session.get(ENDPOINT, {'ModuleId':str(module),'TabId':str(tab), 'RequestVerificationToken':token,'X-Requested-With':'XMLHttpRequest','Referer':url},expected='json')
        links.update(parse_rows(response))
    if len(links)>2000: raise ValueError('SGG: trop de liens')
    return url,'text/html',data,sorted(links)
