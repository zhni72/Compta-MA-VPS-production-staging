"""Bounded HTTPS transport, no proxy, redirects revalidated, IP pinned."""
import http.client
import ipaddress
import socket
import ssl
import time
import os
import re
import subprocess
import tempfile
from pathlib import Path
from email.parser import BytesParser
from urllib.parse import unquote, quote, urlunsplit
from urllib.parse import urlsplit, urljoin, urldefrag
from html.parser import HTMLParser

MAX_BYTES = 32 * 1024 * 1024
HOSTS = frozenset({'www.sgg.gov.ma','sgg.gov.ma','www.finances.gov.ma','finances.gov.ma','www.tax.gov.ma','tax.gov.ma','www.cnss.ma','cnss.ma'})
EXTENSIONS = ('.pdf','.xml','.xsd','.zip','.xlsx','.docx','.xls','.doc')


def checked_url(url, hosts=HOSTS):
    url = urldefrag(url)[0]
    if len(url) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in url) or '\\' in url:
        raise ValueError('URL invalide')
    p = urlsplit(url)
    if p.scheme != 'https' or p.hostname not in hosts or p.username or p.password or p.port not in (None,443):
        raise ValueError('URL hors liste HTTPS autorisee')
    return url


def public_addresses(host):
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError('Resolution DNS non publique')
    return addresses


class PinnedHTTPS(http.client.HTTPSConnection):
    def connect(self):
        last = None
        for family, kind, proto, _, address in public_addresses(self.host):
            s = socket.socket(family, kind, proto)
            try:
                s.settimeout(self.timeout)
                s.connect(address)
                self.sock = self._context.wrap_socket(s, server_hostname=self.host)
                return
            except OSError as exc:
                last = exc
                s.close()
        if isinstance(last, ssl.SSLCertVerificationError):
            raise last
        if isinstance(last, TimeoutError):
            raise TimeoutError(f'CONNECT_TIMEOUT: {self.host}') from last
        raise OSError(f'CONNECT_ERROR: {self.host}: {type(last).__name__}: {last}') from last


def validate_content(data, mime, expected='document'):
    if not data or len(data) > MAX_BYTES:
        raise ValueError('Taille document invalide')
    mime = mime.split(';')[0].lower().strip()
    if data.startswith(b'%PDF-') and mime in ('application/pdf','application/octet-stream'):
        if b'%%EOF' not in data[-4096:]:
            raise ValueError('PDF incomplet')
        return 'application/pdf'
    if expected == 'index' and mime in ('text/html','application/xhtml+xml') and b'<html' in data[:8192].lower():
        return 'text/html'
    if expected == 'document' and mime in ('application/xml','text/xml','application/octet-stream') and data.lstrip().startswith(b'<?xml'):
        # No XML parsing, DTD or entity evaluation.
        if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():
            raise ValueError('DTD ou entite interdite')
        return 'application/xml'
    if expected == 'document' and data.startswith(b'PK\x03\x04') and mime in ('application/zip','application/x-zip-compressed','application/octet-stream','application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','application/vnd.openxmlformats-officedocument.wordprocessingml.document'):
        return 'application/zip'  # opaque; never extracted
    if expected == 'document' and data.startswith(bytes.fromhex('D0CF11E0A1B11AE1')) and mime in ('application/msword','application/vnd.ms-excel','application/octet-stream'):
        return 'application/x-ole-storage'
    raise ValueError('Type ou signature de contenu non reconnu')


def _fetch_python(url, hosts=HOSTS, expected='document'):
    deadline = time.monotonic() + 90
    for _ in range(5):
        url = checked_url(url, hosts)
        p = urlsplit(url)
        if time.monotonic() >= deadline:
            raise TimeoutError('Delai HTTP depasse')
        c = PinnedHTTPS(p.hostname, 443, timeout=15, context=ssl.create_default_context())
        try:
            c.request('GET', (p.path or '/') + ('?' + p.query if p.query else ''), headers={'User-Agent':'LACOMPTA-RegulatoryWatch/1.0','Accept-Encoding':'identity','Accept':'*/*'})
            r = c.getresponse()
            if r.status in (301,302,303,307,308):
                if not r.getheader('Location'):
                    raise ValueError('Redirection sans destination')
                url = urljoin(url,r.getheader('Location'))
                continue
            if r.status != 200:
                raise ValueError(f'HTTP {r.status}')
            if r.getheader('Content-Encoding','identity').lower() != 'identity':
                raise ValueError('Encodage HTTP non pris en charge')
            length = r.getheader('Content-Length')
            if length is not None and not 0 < int(length) <= MAX_BYTES:
                raise ValueError('Content-Length invalide')
            chunks = bytearray()
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError('Delai de lecture depasse')
                block = r.read1(65536)
                if not block:
                    break
                chunks.extend(block)
                if len(chunks) > MAX_BYTES:
                    raise ValueError('Limite de taille depassee')
            if length is not None and len(chunks) != int(length):
                raise ValueError('Transfert incomplet')
            data = bytes(chunks)
            mime = validate_content(data,r.getheader('Content-Type',''),expected)
            if expected == 'index' and mime != 'text/html':
                raise ValueError('Index HTML attendu')
            return url,mime,data
        finally:
            c.close()
    raise ValueError('Trop de redirections')


def _windows_request(url, deadline):
    """One HTTPS GET with Windows trust, pinned public IP, no automatic redirect."""
    p = urlsplit(url)
    curl = Path(os.environ['SystemRoot']) / 'System32' / 'curl.exe'
    if not curl.is_file():
        raise OSError('WINDOWS_CURL_UNAVAILABLE')
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    try:
        info = subprocess.run([str(curl), '-q', '--version'], capture_output=True,
                              timeout=5, check=True, creationflags=flags).stdout.decode('ascii', 'replace')
    except (subprocess.SubprocessError, OSError) as exc:
        raise OSError('WINDOWS_CURL_UNAVAILABLE') from exc
    m = re.match(r'curl (\d+)\.(\d+)\.(\d+)', info)
    if not m or tuple(map(int, m.groups())) < (8, 4, 0) or 'Schannel' not in info:
        raise ValueError('WINDOWS_CURL: Schannel et curl >= 8.4 requis')
    ip = public_addresses(p.hostname)[0][4][0]
    if ':' in ip:
        ip = '[' + ip + ']'
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('WINDOWS_HTTP_TIMEOUT')
    with tempfile.TemporaryDirectory(prefix='lac-reg-') as tmp:
        body, headers = Path(tmp)/'body', Path(tmp)/'headers'
        cmd = [str(curl), '-q', '--silent', '--show-error', '--globoff', '--noproxy', '*',
               '--proto', '=https', '--proto-redir', '=https', '--max-redirs', '0',
               '--resolve', f'{p.hostname}:443:{ip}', '--connect-timeout', '15',
               '--max-time', str(min(30, remaining)), '--max-filesize', str(MAX_BYTES),
               '--header', 'Accept-Encoding: identity', '--user-agent', 'LACOMPTA-RegulatoryWatch/1.1',
               '--dump-header', str(headers), '--output', str(body), '--write-out', '%{http_code}',
               '--url', url]
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=min(35, remaining+2), creationflags=flags)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError('WINDOWS_HTTP_TIMEOUT') from exc
        if result.returncode:
            raise OSError(f'WINDOWS_CURL_{result.returncode}: ' + result.stderr.decode('utf-8','replace')[:500])
        status = int(result.stdout.strip())
        if not headers.is_file() or headers.stat().st_size > 65536:
            raise ValueError('En-tetes HTTP invalides')
        raw = headers.read_bytes().replace(b'\r\n', b'\n').strip()
        blocks = [b for b in raw.split(b'\n\n') if b.startswith(b'HTTP/')]
        if not blocks:
            raise ValueError('En-tetes HTTP absents')
        hdr = BytesParser().parsebytes(blocks[-1].split(b'\n',1)[1]+b'\n\n')
        if status in (301,302,303,307,308):
            return status,hdr,b''
        if status != 200:
            raise ValueError(f'HTTP {status}')
        if not body.is_file() or not 0 < body.stat().st_size <= MAX_BYTES:
            raise ValueError('Taille document invalide')
        data = body.read_bytes()
        return status,hdr,data


def _fetch_windows(url, hosts, expected):
    deadline = time.monotonic()+90
    for _ in range(5):
        url = checked_url(url, hosts)
        status, headers, data = _windows_request(url, deadline)
        if status in (301,302,303,307,308):
            if not headers.get('Location'):
                raise ValueError('Redirection sans destination')
            url = urljoin(url,headers['Location'])
            continue
        if status != 200:
            raise ValueError(f'HTTP {status}')
        if headers.get('Content-Encoding','identity').lower() != 'identity':
            raise ValueError('Encodage HTTP non pris en charge')
        length = headers.get('Content-Length')
        if length is not None and int(length) != len(data):
            raise ValueError('Transfert incomplet')
        mime = validate_content(data,headers.get('Content-Type',''),expected)
        if expected == 'index' and mime != 'text/html':
            raise ValueError('Index HTML attendu')
        return url,mime,data
    raise ValueError('Trop de redirections')


def fetch(url, hosts=HOSTS, expected='document'):
    try:
        return _fetch_python(url,hosts,expected)
    except ssl.SSLCertVerificationError as exc:
        # Alternate trust implementation, not an insecure SSL bypass.
        if os.name == 'nt' and urlsplit(url).hostname in {'www.cnss.ma','cnss.ma'}:
            return _fetch_windows(url,hosts & {'www.cnss.ma','cnss.ma'},expected)
        raise OSError(f"CERTIFICATE_VERIFY_FAILED: {getattr(exc, 'verify_message', str(exc))}") from exc


class Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        for key in ({'a': ('href','data-href','data-url'), 'iframe': ('src',), 'embed': ('src',), 'object': ('data',)}.get(tag, ())):
            if attrs.get(key):
                self.links.append(attrs[key])


def discover(base, data, hosts=HOSTS):
    parser = Links()
    html = data.decode('utf-8',errors='replace')
    parser.feed(html)
    if urlsplit(base).hostname in {'www.sgg.gov.ma','sgg.gov.ma'}:
        # Only literal official BO paths; never execute or interpret JavaScript.
        parser.links.extend(re.findall(r'/BO/(?:FR|AR)/[0-9]+/[0-9]{4}/BO_[0-9]+(?:-[A-Za-z]+)?_(?:Fr|Ar)\.pdf', html, flags=re.I))
    result = set()
    for href in parser.links:
        candidate = urljoin(base,href)
        # MEF publishes HTTP links on its own official HTTPS site. Upgrade only
        # literal same-host publication paths; never request HTTP or arbitrary hosts.
        try:
            target = urlsplit(candidate)
            if (urlsplit(base).hostname == 'www.finances.gov.ma'
                and target.scheme == 'http' and target.netloc == 'www.finances.gov.ma'
                and target.path.startswith('/Publication/')):
                candidate = urlunsplit(('https', target.netloc,
                    quote(target.path, safe="/%:+@!$&'()*,-._~;="), target.query, ''))
        except ValueError:
            continue
        try:
            candidate = checked_url(candidate,hosts)
        except ValueError:
            continue
        if unquote(urlsplit(candidate).path).lower().endswith(EXTENSIONS):
            result.add(candidate)
    if len(result) > 2000:
        raise ValueError('Trop de liens : configuration a affiner')
    return sorted(result)
