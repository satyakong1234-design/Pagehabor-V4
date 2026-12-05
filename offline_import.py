"""Offline import of authorized saved pages. Never makes network requests.

All resources are read from the supplied files; no scripts are executed.
"""
from __future__ import annotations
import hashlib
import io
import posixpath
import plistlib
import re
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlsplit, unquote
from zipfile import ZipFile, BadZipFile
from bs4 import BeautifulSoup, UnicodeDammit
from crawler import CrawlError, ImageBudget, extract_reader_rich, normalize_image

MAX_UPLOAD = 16 * 1024 * 1024
MAX_EXPANDED = 40 * 1024 * 1024
MAX_FILES = 2500
MAX_PAGES = 500
MAX_HTML = 3 * 1024 * 1024
HTML_EXTS = {'.html', '.htm', '.xhtml'}
IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.webp'}
MIME_EXT = {'.png':'image/png','.jpg':'image/jpeg','.jpeg':'image/jpeg','.gif':'image/gif','.webp':'image/webp'}
RASTER = set(MIME_EXT.values())

class NoNetwork:
    def __init__(self, assets): self.assets=assets
    def get_image(self, url, origin):
        raw=self.assets.get(urlsplit(url).path)
        if raw is None: raise CrawlError('Image not embedded in the saved files; no network request made.')
        return normalize_image(raw)

def natural(s):
    return [int(x) if x.isdigit() else x.casefold() for x in re.split(r'(\d+)',s)]

def decode(raw, encoding=None):
    if len(raw) > MAX_HTML:
        raise CrawlError('Saved HTML page exceeds 3 MiB.')
    if encoding:
        try: return raw.decode(encoding, errors='replace')
        except (LookupError, TypeError): pass
    return UnicodeDammit(raw, is_html=True).unicode_markup or raw.decode('utf-8', errors='replace')

def safe_name(name):
    name = name.replace('\\','/')
    p=PurePosixPath(name)
    if p.is_absolute() or '..' in p.parts or not p.parts:
        raise CrawlError('Unsafe ZIP member path.')
    return str(p)

def embed(html, resolver):
    soup=BeautifulSoup(html,'html.parser')
    assets={}; resolved={}
    # Use the actual saved src first (the rendered browser's resource), not a network URL.
    for node in soup.find_all('img'):
        candidates=[node.get(k) for k in ('src','data-src','data-original','data-lazy-src') if node.get(k)]
        chosen=None
        for src in candidates:
            if isinstance(src,str) and src.startswith('data:image/'):
                chosen=src; break
            if not isinstance(src,str): continue
            if src not in resolved:
                result=resolver(src); key=None
                if result:
                    mime,raw=result
                    if mime in RASTER and len(raw)<=1024*1024:
                        key='/asset/'+hashlib.sha256(raw).hexdigest(); assets[key]=raw
                resolved[src]=key
            if resolved[src]: chosen=resolved[src]; break
        for k in ('data-src','data-original','data-lazy-src','srcset'):
            node.attrs.pop(k,None)
        # Blank src is deliberately reported by the existing image budget.
        node['src']=chosen or ''
    return str(soup),NoNetwork(assets)

def unpack_saved(name, raw):
    ext=PurePosixPath(name).suffix.lower()
    if ext in HTML_EXTS:
        yield (name, decode(raw), lambda src:None)
        return
    if ext == '.webarchive':
        try: doc=plistlib.loads(raw)
        except Exception as exc: raise CrawlError('Invalid Safari Web Archive.') from exc
        if not isinstance(doc,dict) or not isinstance(doc.get('WebMainResource'),dict):
            raise CrawlError('Web Archive has no main HTML resource.')
        main=doc['WebMainResource']; data=main.get('WebResourceData')
        if not isinstance(data,bytes): raise CrawlError('Web Archive main resource is missing.')
        if main.get('WebResourceMIMEType','text/html').split(';')[0].lower() not in ('text/html','application/xhtml+xml'):
            raise CrawlError('Web Archive main resource is not HTML.')
        base=main.get('WebResourceURL','')
        resources={}
        for item in doc.get('WebSubresources',[])[:MAX_FILES]:
            if not isinstance(item,dict): continue
            mime=str(item.get('WebResourceMIMEType','')).split(';')[0].lower()
            b=item.get('WebResourceData'); url=item.get('WebResourceURL')
            if mime in RASTER and isinstance(b,bytes) and isinstance(url,str): resources[url]=(mime,b)
        def resolve(src): return resources.get(urljoin(base,src)) or resources.get(src)
        yield (name,decode(data,main.get('WebResourceTextEncodingName')),resolve)
        return
    if ext != '.zip': raise CrawlError('Choose .html, .htm, .webarchive or .zip files.')
    try:
        with ZipFile(io.BytesIO(raw)) as z:
            infos=[v for v in z.infolist() if not v.is_dir()]
            if len(infos)>MAX_FILES or sum(v.file_size for v in infos)>MAX_EXPANDED:
                raise CrawlError('ZIP exceeds safe expanded file count or size limit.')
            members={}
            for v in infos:
                n=safe_name(v.filename)
                if n in members: raise CrawlError('ZIP contains duplicate filenames; rename them first.')
                if v.flag_bits & 1: raise CrawlError('Encrypted ZIP archives are not supported.')
                members[n]=v
            pages=[n for n in members if PurePosixPath(n).suffix.lower() in HTML_EXTS and not n.startswith('__MACOSX/')]
            # A PageHarbor ZIP contains a combined index plus standalone pages. Import the standalone pages once.
            if 'manifest.json' in members and 'index.html' in members and any(n.startswith('chapters/page-') for n in pages):
                pages=[n for n in pages if n!='index.html']
            pages.sort(key=natural)
            if not pages: raise CrawlError('ZIP contains no saved HTML pages.')
            if len(pages)>MAX_PAGES: raise CrawlError('ZIP contains more than 500 saved HTML pages.')
            for p in pages:
                def resolve(src, page=p):
                    u=urlsplit(src)
                    if u.scheme or u.netloc: return None
                    path=posixpath.normpath(posixpath.join(posixpath.dirname(page),unquote(u.path)))
                    if path.startswith('../') or path.startswith('/') or path not in members: return None
                    info=members[path]; mime=MIME_EXT.get(PurePosixPath(path).suffix.lower())
                    if mime and info.file_size<=1024*1024: return mime,z.read(info)
                    return None
                if members[p].file_size>MAX_HTML: raise CrawlError('Saved HTML page exceeds 3 MiB.')
                yield (name+' / '+p,decode(z.read(members[p])),resolve)
    except BadZipFile as exc: raise CrawlError('Invalid ZIP file.') from exc

def import_saved(files, progress=lambda *args:None):
    chapters=[]; records=[]; failures=[]; warnings=[]; total_chars=0
    budget=ImageBudget(asset_limit=4000)
    for i,(name,raw) in enumerate(files,1):
        progress(f'Importing saved file {i}/{len(files)}',min(78,int((i-1)*78/len(files))),budget,len(chapters))
        try:
            for label,html,resolve in unpack_saved(name,raw):
                if len(chapters)>=MAX_PAGES: raise CrawlError('Maximum of 500 imported pages reached.')
                saved0,missing0=budget.saved,budget.missing
                prepared,local_fetcher=embed(html,resolve)
                title,text,blocks,images,notes=extract_reader_rich(prepared,label,'https://offline.invalid/','https://offline.invalid/',local_fetcher,budget)
                if not text.strip() and not images: raise CrawlError('Saved page contains no readable text or images.')
                if total_chars+len(text)>4_000_000: raise CrawlError('Total text limit reached.')
                total_chars+=len(text)
                chapters.append({'n':len(chapters)+1,'title':title,'url':'offline:'+label,'text':text,'blocks':blocks,'warnings':notes})
                records.append({'title':title,'source_file':label,'saved_subpages':1,'expected_subpages':None,'warnings':notes,'image_occurrences_saved':budget.saved-saved0,'image_occurrences_missing':budget.missing-missing0})
                warnings.extend({'title':title,'warning':note} for note in notes)
        except (CrawlError,ValueError,TypeError,OSError) as exc:
            failures.append({'title':name,'reason':str(exc)})
    if not chapters: raise CrawlError(failures[0]['reason'] if failures else 'No readable saved pages supplied.')
    report={'mode':'browser-import','selected_entries':len(files),'saved_entries':len(chapters),'saved_subpages':len(chapters),'saved_images':budget.saved,**budget.stats(),'cache_hits':0,'failures':failures,'warnings':warnings,'chapters':records,'scope':'Only uploaded saved files. Input file order is preserved; HTML members inside ZIP use natural filename order. No network access, no OCR, no paragraph deduplication. Website chapter completeness is not verified.'}
    return chapters,report
