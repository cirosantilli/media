#!/usr/bin/env python3
"""Classify archived site captures offline. Run classify.py --help for the layout and metric."""
import argparse
from collections import defaultdict
from datetime import datetime, timedelta
import hashlib
from io import BytesIO
import json
from os.path import relpath
from pathlib import Path
import re
import sys
import threading
from typing import NamedTuple
from urllib.parse import urlsplit
from zipfile import ZipFile

from bs4 import BeautifulSoup, Comment
import js as JS
import jar as JAR
import swf as SWF

REFERENCE_DUMP = Path(__file__).resolve().parents[2] / 'cia-2010-websites-dump'
CLIENT_VERSION = 5
HIT_SCORE = .85
POLICY = 'heuristic-v8 (highest single or combined rule score, uncalibrated)'


def bytes_hash(data):
    return hashlib.sha256(data).hexdigest()


# Derived from purlicue-news.com, also reproduced on terrain-news.com and
# kings-game.net. Compare bytecode only, so this is evidence of shared code,
# not proof that constant-pool values or server behavior are identical.
METER_REFERENCE = 'purlicue-news.com/20110201122820/netspeed.jar'
METER_SIGNATURE = '90f9afd10e263edfeddbdce6164b79514a1d2e085815fbc73405cc3d143cc4f0'


def meter_signature(raw):
    """Fingerprint a seven-class meter after JAR.inspect has checked its limits."""
    groups = []
    with ZipFile(BytesIO(raw)) as archive:
        for entry in archive.infolist():
            if not entry.filename.endswith('.class'):
                continue
            cf = JAR.ClassFile(archive.read(entry))
            # Only these two constructors contain site-specific defaults.
            configurable = cf.parent in ('java/applet/Applet', 'java/lang/Thread')
            bodies = [hashlib.sha256(m['code']).digest() for m in cf.methods
                      if m['code'] and not (configurable and m['name'] == '<init>')]
            groups.append(hashlib.sha256(b''.join(sorted(bodies))).digest())
    return bytes_hash(b''.join(sorted(groups)))


JS_TOKEN = re.compile(r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[A-Za-z_$][\w$]*|\s+|.''', re.S)
JS_SHORT_IDENTIFIER = re.compile(r'[A-Za-z_$][\w$]{0,2}')
JS_KEYWORDS = set(
    'if else for while return function var this new try catch throw true false null undefined '
    'typeof switch case default break continue delete in instanceof void do with'.split()
)


def javascript_functions(text):
    """Extract and normalize function bodies without executing JavaScript."""
    tokens = JS_TOKEN.findall(text)
    functions = []
    for start, token in enumerate(tokens):
        if token != 'function':
            continue
        try:
            opening = tokens.index('{', start + 1)
        except ValueError:
            continue
        depth = 1
        end = opening + 1
        while end < len(tokens) and depth:
            if tokens[end] == '{':
                depth += 1
            elif tokens[end] == '}':
                depth -= 1
            end += 1
        fragment = tokens[start:end]
        names = {}
        canonical = []
        for token in fragment:
            if token.isspace():
                continue
            if JS_SHORT_IDENTIFIER.fullmatch(token) and token not in JS_KEYWORDS:
                token = names.setdefault(token, f'ID{len(names)}')
            canonical.append(token)
        functions.append({'source': ''.join(fragment), 'canonical': ''.join(canonical)})
    return functions


class Fingerprints:
    def __init__(self, dump=REFERENCE_DUMP, relative_to=None):
        self.dump = dump
        self.relative_to = relative_to
        self.lock = threading.Lock()
        self.content = {}
        captures = Path(__file__).with_name('comms-reverse') / 'jar/captures.json'
        self.recovered_jars = {v['sha256']: v['capture'] for v in json.loads(captures.read_text()).values()}
        self.recovered_jars['39d24c833ce95215ef883b630b1d8781ffc128d23a3776f256e4c1aa965c7713'] = (
            'www.neweladserver1.com/20100811000902/newel.jar')
        self.messaging_functions = {}
        self.results = {}
        for rel in (
            'networkconnectionsite.com/20110208004203/netnews.js',
            'todaysnewsandweather-ru.com/20110207094735/blacksea.js',
        ):
            path = dump / rel
            if path.is_file():
                self.messaging_functions[rel] = {
                    f['canonical'] for f in javascript_functions(path.read_text(errors='replace'))
                    if len(f['canonical']) >= 80
                }
        for rel in ['myportaltonews.com/20110209072349/mp2news.js', 'playbackpolitics.com/20110207234719/politics.js', 'www.kessingerssportsnews.com/20100512214301/football.js', 'globalbaseballnews.com/20110129005017/baseball.js']:
            path = dump / rel
            if path.exists(): self.content[rel] = {f['canonical'] for f in javascript_functions(path.read_text()) if len(f['canonical']) >= 80}
        # Hash only the executable body after the marker; site-specific prefixes vary.
        self.messaging = {
            'a236b45dc615f260425470b1c8e2f7517e8e69dd05fb7447ff4c1c3b391cbbae': 'networkconnectionsite.com/20110208004203/netnews.js',
            '557f3881a0b1175cf332220954bdeefef3042981d4f430761ac2ada1ab8f5bb1': 'insightnewsnow.com/20110201213136/insight.js',
            '0cbeec3645bf4cadda326bdb3fb6e87ba7bfd5d21e873aa5a540964c7a108733': 'nigerianewsonthenet.com/20110128081442/niger.js',
        }

    def inspect(self, record, kind):
        path = Path(record['path']);raw = path.read_bytes();digest = bytes_hash(raw)
        key = digest, kind
        with self.lock:
            if key in self.results:
                return self.results[key]
            result = {'sha256': digest, 'kind': kind, 'scanner_version': CLIENT_VERSION, 'hit_probability': None, 'assessment': 'No matching fingerprint established.'}
            try:
                if kind == 'jar':
                    configs = []
                    summary = JAR.inspect(path, lambda r: configs.append(r) if r.get('kind') == 'config' else None)
                    summary.pop('jar', None)
                    result.update(jar=summary, decoded_configs=configs)
                    family = summary.get('client_family', 'unclassified')
                    result['family'] = family
                    resource = summary.get('client_family_evidence', {}).get('resource')
                    decoded = any(r.get('entry') == resource and r.get('encoding') for r in summary.get('resources', []))
                    if digest in self.recovered_jars:
                        result.update(hit_probability=.97, assessment='Exact archived binary of a reverse-engineered client; shared implementation evidence.',
                                      reference=self.recovered_jars[digest])
                    elif not decoded and family in ('jar-resources-messaging', 'jar-content-transport', 'jar-js-content-transport'):
                        result.update(assessment='Configuration filename matches, but its encoding was not verified.')
                    elif family in ('jar-resources-messaging', 'jar-slideshow', 'jar-scrolling', 'jar-authenticated-content-unknown'):
                        result.update(hit_probability=.98, assessment='Distinctive recovered messaging/authenticated client family.')
                    elif family in ('jar-content-transport', 'jar-js-content-transport'):
                        result.update(hit_probability=.85, assessment='Known encrypted content-transport family; standalone messaging not established.')
                    elif (family == 'jar-legacy-bandwidth-meter' and summary['classes'] == 7
                          and not summary['errors'] and meter_signature(raw) == METER_SIGNATURE):
                        result.update(rule='jar_meter_code', hit_probability=.75, reference=METER_REFERENCE,
                                      assessment='83 method bodies match the seven-class meter after excluding two configurable constructors.')
                    elif family in ('jar-bandwidth-meter', 'jar-legacy-bandwidth-meter', 'jar-weather-client'):
                        result.update(hit_probability=.50, assessment='Known meter/weather client pattern; not sufficient evidence of covert messaging.')
                elif kind == 'swf':
                    inventory, data, blocks, strings = SWF.inspect(path, include_tags=False)
                    inventory.pop('swf', None)
                    result['swf'] = inventory
                    if inventory['shape_sha256'] == SWF.CORPUS_SHAPE:
                        result.update(hit_probability=.85, assessment='Matches known Flash content-loader instruction shape; messaging UI not established.')
                    result['embedded_urls'] = list(dict.fromkeys(s['value'] for s in strings if re.match(r'https?://|/?servlet/', s['value'])))
                else:
                    text = raw.decode('utf-8', 'replace').replace('\r\n','\n').replace('\r','\n');start = text.find('function mj()')
                    reference = self.messaging.get(bytes_hash(text[start:].encode())) if start >= 0 else None
                    if reference:
                        result.update(hit_probability=.99, assessment='Exact executable-body match to a known JavaScript messaging client.', reference=reference)
                    elif len(text) <= 200000 and all(marker in text for marker in (
                            'function func0', 'displayDiv', 'XMLHttpRequest', '/cgi-bin/')):
                        functions = {f['canonical'] for f in javascript_functions(text)}
                        matches = [(len(functions & known), ref) for ref, known in self.messaging_functions.items()]
                        count, ref = max(matches, default=(0, None))
                        if count >= 80:
                            result.update(
                                hit_probability=.99, matching_functions=count, reference=ref,
                                assessment='Messaging client matches known login, inbox, composer and transport functions.')
                    if result['hit_probability'] is None and len(text) <= 200000 and 'prototype' in text and 'setInterval' in text:
                        functions = javascript_functions(text)
                        for ref, known in self.content.items():
                            matches = [f for f in functions if f['canonical'] in known]
                            renderer = any('getElementById' in f['source'] and 'innerHTML' in f['source'] for f in matches)
                            buffer = any('return false' in f['source'] and re.search(r'this\.\w+\[this\.\w+\]=false', f['source']) for f in matches)
                            if len(matches) >= 16 and renderer and buffer and len(matches) > result.get('matching_functions', 0):
                                result.update(hit_probability=.97, assessment='Normalized buffer/renderer/polling functions match known content client; standalone messaging not established.', matching_functions=len(matches), reference=ref)
                    if result['hit_probability'] is None:
                        if all(pattern.search(text) for pattern in JS.MESSAGING.values()):
                            result.update(hit_probability=.95, assessment='Password form, submit callback, displayDiv renderer and HTTP client match the recovered JavaScript login.')
                        elif all(pattern.search(text) for pattern in JS.CONTENT_TRANSPORT.values()):
                            for format_name, patterns in JS.RESPONSE_PARSERS.items():
                                if all(pattern.search(text) for pattern in patterns.values()):
                                    result.update(hit_probability=.85, assessment=f'Polling, renderer, HTTP compatibility and {format_name} parser match the recovered content client.')
                                    break
            except Exception as error:
                result.update(error=str(error), assessment='Static inspection incomplete; do not treat as a negative result.')
            if result.get('reference') and self.relative_to is not None:
                result['reference'] = relpath(self.dump / result['reference'], self.relative_to)
            self.results[key] = result
            return result



class Match(NamedTuple):
    rule: str
    score: float
    detail: str


# The exact misspelling and adjacent layout comments recur in docnews.css
# (d-words.com), capture-nature.com, starwarsweb.net and thecricketfan.com.
BULLET = 'always put at the begining of the css to eliminate the bullets'
LAYOUT = ('wrap defines the size of the website', 'topbanner defines the size of the banner',
          'navbar defines the size of the navbar', 'maincontent defines the size of the main content below the banner',
          'content_box defines the size of the main content below the banner')


REFERENCES = {
    'psd_page': 'intlnewsmart.com/20110202053432/index.html; webofcheer.com/20110207150839/index.html',
    'psd_page2_grid': 'abbozzo.net/20101228230643/index.html',
    'annotated_wrappage': 'venabucear.com/20090402140341/index.html',
    'annotated_subpages': 'www.24hoursprimenews.com/20090629065757/africa.html',
    'annotated_torso': 'www.ecobeatnews.com/20101114084050/index.html',
    'regional_feed_nav': 'kairuafricanews.com/20110207183512/index.html',
    'world_news_nav': 'cityworldnewsnow.com/20110207135755/index.html',
    'html_applet_cabbase': 'newsworldsite.com/20110208071937/index.html',
    'annotated_feed': 'kickofffootballnews.com/20100512232625/rss_football.html',
    'css_feed_colors': 'outdooractivesports.com/20110202113838/style.css',
    'css_list_chroma': 'worldnewsandent.com/20110210043932/news.css',
    'css_bullet': 'starwarsweb.net/20101230033457/force.css',
    'css_bullet_layout': 'capture-nature.com/20110201104831/photo.css',
    'css_layout': 'd-words.com/20110207095308/docnews.css',
    'js_mount_and_init': 'classymotors.net/20110106000954/index.html',
    'servlet_iframe_poll': 'www.sabiostrategies.com/20100127023557/index.html',
    'cgi_placeholders': 'www.worldnewsandent.com/20110208085816/login.html',
    'cgi_login_form': 'www.businessexchangetoday.com/20130904185542/cgi-bin/business.cgi',
    'webmail_servlet_form': 'construction-zones.com/20091130144158/login.html',
}


def css_matches(text):
    comments = {' '.join(c.lower().split()).rstrip('. ') for c in re.findall(r'/\*(.*?)\*/', text, re.S)}
    layout = [comment for comment in LAYOUT if comment in comments]
    matches = []
    if BULLET in comments:
        matches.append(Match('css_bullet_layout' if layout else 'css_bullet', .88 if len(layout) >= 2 else .65,
                             'CSS comments: ' + ' | '.join([BULLET, *layout])))
    elif len(layout) >= 3:
        matches.append(Match('css_layout', .65, 'CSS comments: ' + ' | '.join(layout)))
    rules = re.sub(r'/\*.*?\*/', '', text.lower(), flags=re.S)
    if ('whole list info' in comments and 'row & description of link' in comments
            and re.search(r'\bchroma\(\s*color\s*=\s*#123456\s*\)', rules)
            and re.search(r'scrollbar-face-color\s*:\s*#123456\b', rules)):
        matches.append(Match('css_list_chroma', .88, 'Both list comments with Chroma(Color=#123456) and matching scrollbar-face-color'))
    if (any(re.fullmatch(r'background-color\s*:\s*#3b433a\s*;\s*border-bottom\s*:\s*double 3px #2f422d\s*;?', c) for c in comments)
            and re.search(r'#infofeed\b|\.wireframemenu\b', rules)):
        matches.append(Match('css_feed_colors', .88, 'Commented #3b433a background and double #2f422d border with the feed/menu selector'))
    return matches


def meter_layout_match(captures):
    """Require two independent fingerprints from the same period on one site."""
    dated = []
    for rule, stamp, path in captures:
        if rule not in ('jar_meter_code', 'css_bullet_layout'):
            continue
        try:
            when = datetime.strptime(stamp, '%Y%m%d%H%M%S')
        except (TypeError, ValueError):
            continue
        dated.append((when, rule, path))
    dated.sort()
    # The closest cross-rule pair must be adjacent in timestamp order.
    for (start, first, a), (end, second, b) in zip(dated, dated[1:]):
        if first != second and end - start <= timedelta(days=31):
            return Match('meter_with_css', .90,
                         'Matching meter code and CSS bullet and layout comments captured within 31 days'), [a, b]
    return None


# Common authoring tools indicate candidates only. Their scores never add up.
HINTS = {
    'cgi_template': (r'\bCGI_form\b', .20), 'cgi_variables': (r'\bCGI_V[12]\b', .20),
    'js_bootstrap': (r'window\.onload\s*=\s*func0\b', .45),
    'servlet': (r'/servlet/', .20), 'swf': (r'\.swf\b', .20),
    'rss_to_javascript': (r'convert\.rss-to-javascript\.com/\?simple_chan=', .30),
    'feed2js': (r'feed2js\.php', .30), 'rss_items': (r'rss[-_]items?', .30),
    'image_slices': (r'ImageReady Slices|(?:banner|header|index|img)[_-]\d\d\.(?:gif|jpg|png)', .30),
    'secure_subdomain': (r'https?://(?:secure|ssl|members|webmail)\.', .20),
    'login_page': (r'(?:login|logon|members?)\.(?:html?|php|asp)', .20),
}
PARKING = re.compile(r'mcc\.godaddy\.com/parked|adsense/domains|parking-lander|This web page is parked FREE, courtesy of GoDaddy\.com', re.I)
HOSTING_SETUP_MESSAGE = re.compile(
    r'Your account has been created\.\s*<br\s*/?>\s*You can access your Web site right away using', re.I)


# Cheap prefilter for the full DOM checks, including interior content pages.
LAYOUT_MARKUP = re.compile(r'ends?_wrappage|ends_subpages|torsocontainer|rss_english_news_africa|rssfeedtitle|AP\s+Top\s+Headlines', re.I)
REGIONAL_FEEDS = [f'rss_english_news_{region}.html' for region in
                  ('africa', 'centralafrica', 'eastafrica', 'northafrica', 'westafrica')]
WORLD_FEEDS = ('Yahoo', 'AP Top Headlines', 'BBC News', 'CBC', 'CTV', 'Google News',
               "Int'l Herald Tribune", 'UN News Center', 'NPR')
WORLD_NEWS_LINKS = (
    ('CNN - Cable News Network', 'http://www.cnn.com/'),
    ('Guardian Unlimited', 'http://www.guardian.co.uk/'),
    ('International Herald Tribune', 'http://www.iht.com/'),
    ('Reuters', 'http://www.reuters.com/'),
    ('Yahoo News', 'http://news.yahoo.com/'),
    ('News.com.au', 'http://www.news.com.au/'),
    ('Topix', 'http://www.topix.com/'),
    ('Radio Netherlands', 'http://www.radionetherlands.nl/'),
    ('Der Spiegel', 'http://www.spiegel.de/international/'),
    ('EuroNews', 'http://www.euronews.net/'),
    ('France 24', 'http://www.france24.com/'),
    ('CTV News', 'http://www.ctv.ca/news'),
    ('Sky News', 'http://news.sky.com/'),
)


def world_news_nav(soup):
    # City World News has additional entries interleaved in both lists.
    # Keep the order and the link destinations, ignoring icons and descriptions.
    def ordered(expected, items):
        remaining = iter(items)
        return all(value in remaining for value in expected)

    feeds = directory = False
    for menu in soup.find_all('ul'):
        targets = defaultdict(list)
        links = []
        for a in menu.find_all('a', href=True):
            label = ' '.join(a.get_text(' ', strip=True).split())
            href = a['href'].strip()
            links.append((label, href))
            target = a.get('target', '').strip()
            if target and not target.startswith('_') and re.fullmatch(r'(?:\./|/)?[\w-]+\.html?', href, re.I):
                targets[target].append(label)
        feeds |= any(ordered(WORLD_FEEDS, labels) for labels in targets.values())
        directory |= ordered(WORLD_NEWS_LINKS, links)
    if feeds:
        detail = 'Nine ordered local RSS links from Yahoo to NPR share one target'
        if directory:
            detail += ', plus 13 ordered news links with matching labels and URLs'
        return Match('world_news_nav', .90 if directory else .65, detail)


PSD_EXPORT = re.compile(
    r'(?:ImageReady|Save for Web)\s+(?:Slices|Preload Script)\s*'
    r'\(([^()\r\n]+?)\.psd(?:\s*-\s*Slices:.*?)?\)', re.I)
PAGE_NAME = re.compile(r'(?:pg|page)[12][a-c]?', re.I)


def photoshop_matches(soup):
    """An exported title and its PSD name are a single piece of evidence."""
    title = soup.title.get_text(strip=True) if soup.title else ''
    for comment in soup.find_all(string=lambda node: isinstance(node, Comment)):
        source = PSD_EXPORT.fullmatch(comment.strip())
        if not source:
            continue
        stem = source[1]
        same = title.casefold() == stem.casefold()
        detail = stem + '.psd' + (f' matches <title>{title}</title>' if same else '')
        if not PAGE_NAME.fullmatch(stem):
            yield Match('psd_source', .30 if same else .20, detail)
            continue
        yield Match('psd_page', .65 if same else .40, detail)
        # page2.psd also occurs on unrelated pages. Compare the banner and
        # column boundaries of the very next table, including their order.
        if stem.lower() != 'page2':
            continue
        table = comment.find_next_sibling()
        if table is None or table.name != 'table' or table.get('width') != '780':
            continue
        sizes = [(img.get('width'), img.get('height')) for img in table.find_all('img')]
        banner = [('195', height) for height in ('100', '99', '100') for _ in range(4)]
        columns = [width for width, height in sizes if height == '1']
        if sizes[:12] == banner and columns == '9 186 55 9 131 195 32 9 144 10'.split():
            yield Match('psd_page2_grid', .88, 'page2.psd, 4 x 3 banner (195 wide, heights 100/99/100), '
                        'spacer widths ' + ', '.join(columns))


def layout_matches(soup):
    comments = {' '.join(c.lower().split()) for c in soup.find_all(string=lambda node: isinstance(node, Comment))}
    matches = []
    if nav := world_news_nav(soup):
        matches.append(nav)
    for wrapper, closing, rule, score in (
            ('wrappage', {'ends_wrappage', 'end_wrappage'}, 'annotated_wrappage', .88),
            ('subpages', {'ends_subpages'}, 'annotated_subpages', .70)):
        if comments.isdisjoint(closing):
            continue
        container = soup.find('div', id=wrapper)
        if container is None:
            continue
        # Different pages use different column names. Check that the comments
        # actually name inner layout elements, independently of the wrapper.
        names = set()
        for child in container.find_all('div'):
            names.update(child.get('class', []))
            if child.get('id'):
                names.add(child['id'])
        inner_comments = {c.strip().lower() for c in container.find_all(string=lambda node: isinstance(node, Comment))}
        annotated = sorted(n for n in names if 'ends_' + n.lower() in inner_comments)
        if len(annotated) >= 2:
            matches.append(Match(rule, score, f'div#{wrapper} and its closing comment, with ends_ comments for ' + ', '.join(annotated)))
    if {'end torsocontainer', 'end mainnews', 'end dmozcontent'} <= comments:
        torso = soup.find('div', id='torsocontainer')
        if torso and torso.find(id='mainnews') and torso.find(id='sidebar'):
            matches.append(Match('annotated_torso', .88, 'torsocontainer encloses mainnews and sidebar with mainnews, dmozcontent and torsocontainer closing comments'))
    if soup.find('iframe', attrs={'name': 'feed'}):
        links = [a['href'].removeprefix('./') for a in soup.find_all('a', href=True, target='feed')]
        if any(links[i:i + len(REGIONAL_FEEDS)] == REGIONAL_FEEDS for i in range(len(links))):
            matches.append(Match('regional_feed_nav', .88, 'Five ordered local rss_english_news_ regional links target the named feed iframe'))
    for feed in soup.find_all('div', id='rssfeed'):
        title = feed.find_previous_sibling()
        if not title or 'rssfeedtitle' not in title.get('class', []):
            continue
        markers = []
        for node in feed.descendants:
            if isinstance(node, Comment):
                markers.append(node.strip().lower())
            elif getattr(node, 'name', None) == 'script' and 'feed2js.php' in node.get('src', '').lower():
                markers.append('feed2js script')
        if any(markers[i:i+3] == ['start feed', 'feed2js script', 'end feed'] for i in range(len(markers))):
            matches.append(Match('annotated_feed', .70, 'rssfeedtitle precedes #rssfeed with Feed2JS between START FEED and END FEED comments'))
            break
    return matches


JAR_SUFFIX = re.compile(r'\.jar(?:$|;)', re.I)
MERCHANTQUEST_LINK = re.compile(
    r'(?:https?:)?//(?P<subdomains>(?:[a-z0-9-]+\.)*)merchantquest\.net\.?(?::[0-9]+)?(?:[/#?]|$)', re.I)
SHARED_HOST_LINK = re.compile(
    r'(?:https?:)?//(?:[\w.-]+\.(?:ixwebhosting\.com|hostexcellence\.com|accu-find\.com|safesecureweb\.com|'
    r'securewebsession\.com|hrwebservices\.net|hostassured\.com)|secure-cart\.net)(?::\d+)?/', re.I)
HOSTING_CGI_LINK = re.compile(
    r'(?:https?:)?//[\w.-]+\.c\d+\.(?:ixwebhosting|hostexcellence)\.com/cgi-bin/[\w-]+\.cgi(?:$|[?#])', re.I)
SHARED_ACCOUNT_CGI = re.compile(
    r'https://(?:'
    r'secure\d+\.accu-find\.com/[\w-]+-bin/'
    r'|(?:www\d+\.safesecureweb\.com|secure\d+\.securewebsession\.com|host\.hostassured\.com)/[\w.-]+/cgi-bin/'
    r'|(?:securehost\d+\.hrwebservices\.net|secure-cart\.net)/~[\w-]+/cgi-bin/'
    r')[\w-]+\.cgi(?:$|[?#])', re.I)
SHARED_ACCOUNT_LOGIN = re.compile(
    r'https://(?:[\w.-]+\.c\d+\.(?:ixwebhosting|hostexcellence)\.com/|host\.hostassured\.com/[\w.-]+/)'
    r'(?:login|logon|members?)\.(?:html?|php|asp)(?:$|[?#])', re.I)


def html_jar_matches(soup):
    """Report the target written in the HTML, independently of archive coverage."""
    matches = []
    for tag in soup.find_all(['a', 'link', 'applet', 'object', 'param', 'embed']):
        if tag.name in ('a', 'link'):
            targets = [tag.get('href', '')]
        elif tag.name == 'param':
            if tag.get('name', '').lower() not in ('archive', 'java_archive', 'cache_archive', 'src'):
                continue
            targets = re.split(r'[,\s]+', tag.get('value', ''))
        elif tag.name == 'embed':
            targets = [tag.get('src', '')] + re.split(r'[,\s]+', tag.get('archive', ''))
        else:
            targets = [tag.get('data', '')] + re.split(r'[,\s]+', tag.get('archive', ''))
        is_applet = tag.name == 'applet' or (tag.name == 'param' and tag.find_parent('applet') is not None)
        rule = 'html_applet' if is_applet else 'link_to_jar'
        score = .25 if is_applet else .15
        for target in targets:
            target = target.strip()
            if JAR_SUFFIX.search(re.split(r'[?#]', target, maxsplit=1)[0]):
                matches.append(Match(rule, score, target))
        if tag.name == 'applet' and tag.has_attr('mayscript') and not tag.get('codebase'):
            archive = re.fullmatch(r'([\w-]+)\.jar', tag.get('archive', '').strip(), re.I)
            code = tag.get('code', '').strip()
            params = tag.find_all('param')
            if (archive and re.fullmatch(r'(?:[\w$]+\.)+[\w$]+', code.removesuffix('.class')) and len(params) == 1
                    and params[0].get('name', '').lower() == 'cabbase'
                    and params[0].get('value', '').strip().lower() == archive[1].lower() + '.cab'):
                matches.append(Match('html_applet_cabbase', .78, f'{code}, {archive[0]} and matching CABBASE with MAYSCRIPT'))
    return matches


def html_evidence(data, soup=None):
    text = data.decode('utf-8', 'replace')
    matches = []
    markers = {}
    for name, (pattern, score) in HINTS.items():
        found = re.search(pattern, text, re.I)
        markers[name] = bool(found)
        if found:
            matches.append(Match(name, score, found[0]))
    markers['jar'] = bool(re.search(r'\.jar\b', text, re.I))
    markers.update(wordpress=bool(re.search('wp-content|wp-includes', text, re.I)),
                   parking=bool(PARKING.search(text)))
    if markers['parking']:
        return markers, [], 'Parking page'
    if HOSTING_SETUP_MESSAGE.search(text) and re.search(r'/servlet/psoft\.(?:hsphere\.cp|masonry\.builder)\b', text, re.I):
        return markers, [], 'H-Sphere hosting setup page'
    if re.search(r'<h3>\s*Error\. Page cannot be displayed\. Please contact your service provider for more details\.\s*(?:\(\d+\))?\s*</h3>', text, re.I):
        return markers, [], 'Hosting provider error page'
    if re.search(rb'<title\b[^>]*>\s*(?:Wayback Machine|Welcome to the US Petabox)\s*</title>|Wayback Machine.{0,100}has not archived|This URL has been excluded from the Wayback Machine', data[:16384], re.I):
        return markers, [], 'Archive error page'
    layout = LAYOUT_MARKUP.search(text)
    psd = PSD_EXPORT.search(text)
    if (markers['jar'] or layout or psd or SHARED_HOST_LINK.search(text)
            or re.search(r'<form\b|\bdisplayDiv\s*=|/servlet/|<style\b|merchantquest\.net', text, re.I)):
        if soup is None:
            soup = BeautifulSoup(data, 'html.parser')
        if markers['jar']:
            matches.extend(html_jar_matches(soup) or [Match('jar_text_mention', .10, '.jar appears in page source')])
        if layout:
            matches.extend(layout_matches(soup))
        if psd:
            matches.extend(photoshop_matches(soup))
        for style in soup.find_all('style'):
            matches.extend(css_matches(style.get_text()))
        for form in soup.find_all('form'):
            inputs = form.find_all('input')
            if form.has_attr('cgi_form') and all(any(i.has_attr(attr) for i in inputs) for attr in ('cgi_v1', 'cgi_v2')):
                matches.append(Match('cgi_placeholders', .98, '<form CGI_form> with input attributes CGI_V1 and CGI_V2'))
            action = form.get('action', '')
            fields = {(i.get('name', '').lower(), i.get('type', 'text').lower(), i.get('tabindex')) for i in inputs}
            is_post = form.get('method', '').lower() == 'post'
            if (is_post and form.get('name', '').lower() == 'index' and form.get('enctype', '').lower() == 'multipart/form-data'
                    and form.get('autocomplete', '').lower() == 'off' and re.search(r'/cgi-bin/[^/?]+\.cgi$', action, re.I)
                    and {('username', 'text', '1'), ('password', 'password', '2')} <= fields
                    and any(i.get('type', '').lower() == 'submit' and i.get('tabindex') == '3' for i in inputs)):
                matches.append(Match('cgi_login_form', .92, f'index multipart POST to {action}, username/password/submit at tab indices 1/2/3'))
            if (is_post and action.endswith('/email/WebmailServlet') and ('userid', 'text', '1') in fields
                    and form.get('autocomplete', '').lower() == 'off'
                    and any(i.get('type', '').lower() == 'submit' and i.get('tabindex') == '2' for i in inputs)):
                matches.append(Match('webmail_servlet_form', .89, f'POST to {action}, userid/login at tab indices 1/2'))
        scripts = '\n'.join(tag.get_text() for tag in soup.find_all('script'))
        mount = re.search(r'''\bdisplayDiv\s*=\s*["']([\w:-]+)["']''', scripts)
        # Some originals have duplicate body onload attributes; HTML parsers discard one.
        startup = re.search(r'window\.onload\s*=\s*func0\b', scripts) or re.search(
            r'''<body\b[^>]*\bonload\s*=\s*["']?\s*func0\s*\(''', text, re.I)
        if mount and startup and soup.find(id=mount[1]):
            matches.append(Match('js_mount_and_init', .93, f'displayDiv="{mount[1]}", matching element ID and func0 on load'))
        poll = re.search(r'''\{\s*\w+\s*:\s*["'](/servlet/[\w/-]+)["']\s*,\s*\w+\s*:\s*["']iframe["']\s*\}\s*\]\s*;\s*\w+\(\w+,\s*4000\)''', scripts)
        if poll and re.search(r'window\.onload\s*=', scripts):
            matches.append(Match('servlet_iframe_poll', .90, f'Inline iframe config for {poll[1]}, 4000 ms polling and onload assignment'))
        for link in soup.find_all(['a', 'area'], href=True):
            href = link['href'].strip()
            if HOSTING_CGI_LINK.match(href):
                matches.append(Match('hosting_cgi_link', .65, href))
            elif SHARED_ACCOUNT_CGI.match(href):
                matches.append(Match('shared_host_cgi_link', .55, href))
            elif SHARED_ACCOUNT_LOGIN.match(href):
                matches.append(Match('shared_host_login_link', .50, href))
            merchantquest = MERCHANTQUEST_LINK.match(href.strip())
            if merchantquest:
                # FutureQuest documented x<customer>.merchantquest.net for shared HTTPS.
                subdomains = merchantquest['subdomains'].lower().removeprefix('www.')
                if re.fullmatch(r'x[a-z0-9-]+\.', subdomains):
                    matches.append(Match('merchantquest_x_link', .35, href))
                else:
                    matches.append(Match('merchantquest_link', .30, href))
    return markers, list(dict.fromkeys(matches)), None


def classify_html(data, *, collect_matches=None):
    """The scanner also needs the parsed homepage to extract links."""
    soup = BeautifulSoup(data, 'html.parser')
    markers, matches, excluded = html_evidence(data, soup)
    if collect_matches is not None:
        collect_matches.extend(matches)
    title = soup.title.get_text(' ', strip=True) if soup.title else ''
    score = None if excluded else max((m.score for m in matches), default=0.0)
    reasons = [f'{m.rule}: {m.detail}' for m in matches] or [excluded or 'No distinctive HTML fingerprint']
    return soup, title, markers, score, reasons


def verdict(score):
    if score is None:
        return 'uncertain'
    if score >= .95:
        return 'strong_family_match'
    if score >= HIT_SCORE:
        return 'probable_family_match'
    if score >= .25:
        return 'candidate'
    return 'no_distinctive_fingerprint_in_entry'

STAMP = re.compile(r'\d{14}')
HTML_HEAD = re.compile(rb'<(?:!doctype\s+html|html|head|body|frameset|form)(?:\s|>)', re.I)
HTML_EXT = {'.htm', '.html', '.xhtml', '.shtml', '.php', '.cgi', '.asp', '.aspx', '.jsp'}
CLIENT_EXT = {'.jar': 'jar', '.swf': 'swf', '.js': 'js', '.mjs': 'js'}


def timestamps(directory):
    return sorted(p for p in directory.iterdir() if STAMP.fullmatch(p.name) and p.is_dir() and not p.is_symlink())


def captures(stamps, extras, root):
    for stamp in stamps:
        for path in sorted(stamp.rglob('*')):
            if not path.is_symlink() and path.is_file() and not path.name.endswith('.new'):
                yield path
    for path in extras:
        if path.is_file() and path.resolve().is_relative_to(root):
            yield path


def read_manifest(root, selected=None):
    """Look up actual HTTP metadata and reattach hashed paths to their original hosts."""
    by_path = {}
    extras = defaultdict(set)
    legacy = root / 'meta.json'
    manifests = [legacy] if legacy.is_file() else (
        host / 'meta.json' for host in root.iterdir()
        if not host.name.startswith('.') and (selected is None or site_name(host.name) in selected)
        and not host.is_symlink() and host.is_dir())
    for manifest in manifests:
        if manifest.is_symlink() or not manifest.is_file():
            continue
        for replay, entry in json.loads(manifest.read_text()).items():
            if not isinstance(entry, dict) or 'path' not in entry:
                continue
            capture = re.search(r'/web/(\d{14})[a-z_]*/(https?://.+)', replay)
            if not capture:
                continue
            try:
                original = urlsplit(capture[2])
            except ValueError:
                continue
            path = root / entry['path']
            by_path[path] = (original.path, entry.get('content_type', '').split(';')[0].lower(),
                             int(entry.get('http', {}).get('status', entry.get('http_status', 200))), replay)
            if re.fullmatch(r'\.by-url/[0-9a-f]{2}/[0-9a-f]{64}', entry['path']):
                extras[original.netloc].add(path)
    return by_path, extras


def inspect_capture(path, metadata, fp):
    name, mime, status, replay = metadata
    if not 200 <= status < 300:
        return None, [], None
    suffix = Path(name.split('?', 1)[0]).suffix.lower()
    with path.open('rb') as f:
        head = f.read(8192)
    if head.startswith(b'PK\x03\x04') and (suffix == '.jar' or 'java-archive' in mime):
        kind = 'jar'
    elif head.startswith((b'FWS', b'ZWS', b'CWS')):
        kind = 'swf'
    elif (JS.HTML_RESPONSE.match(head.removeprefix(b'\xef\xbb\xbf')) or
          (suffix not in CLIENT_EXT and 'javascript' not in mime and
           (HTML_HEAD.search(head) or (mime == 'text/html' or suffix in HTML_EXT) and b'<' in head))):
        _, matches, excluded = html_evidence(path.read_bytes())
        return (None if excluded else 'html'), matches, excluded
    elif mime == 'text/css' or suffix == '.css':
        return 'css', css_matches(path.read_text(errors='replace')), None
    elif suffix in CLIENT_EXT or 'javascript' in mime or 'java-archive' in mime:
        kind = CLIENT_EXT.get(suffix) or ('js' if 'javascript' in mime else 'jar')
    else:
        return None, [], None
    result = fp.inspect({'path': path}, kind)
    if result.get('error') or result.get('jar', {}).get('valid_zip') is False:
        return None, [], 'Client inspection incomplete: ' + (result.get('error') or 'invalid JAR')
    if result['hit_probability'] is None:
        return kind, [], None
    detail = result['assessment'] + ' SHA-256 ' + result['sha256']
    if result.get('family') not in (None, 'unclassified'):
        detail += ', ' + result['family']
    if result.get('reference'):
        detail += ', reference ' + result['reference']
    if 'matching_functions' in result:
        detail += f", {result['matching_functions']} matching functions"
    return kind, [Match(result.get('rule', kind + '_family'), result['hit_probability'], detail)], None


def report_site(site, paths, by_path, root, fp):
    evidence = defaultdict(list)
    dated = []
    counts = defaultdict(int)
    notes = defaultdict(list)
    for path in paths:
        rel = path.relative_to(root).as_posix()
        metadata = by_path.get(path, (path.name, '', 200, None))
        if rel.startswith('.by-url/') and metadata[3]:
            rel += ' (' + metadata[3] + ')'
        try:
            kind, matches, note = inspect_capture(path, metadata, fp)
        except (OSError, UnicodeError) as error:
            kind, matches, note = None, [], str(error)
        if kind:
            counts[kind] += 1
        if note:
            notes[note].append(rel)
        for match in matches:
            evidence[match].append(rel)
            if match.rule in ('jar_meter_code', 'css_bullet_layout'):
                stamp = (metadata[3].split('/web/', 1)[1][:14] if metadata[3] else rel.split('/')[1])
                dated.append((match.rule, stamp, rel))
    combined = meter_layout_match(dated)
    if combined:
        match, sources = combined
        evidence[match].extend(sources)
    score = max((m.score for m in evidence), default=0)
    label = ('HIT' if score >= HIT_SCORE else 'MISS') if counts else 'UNASSESSED'
    display = f'{score:.2f}' if counts else '-'
    coverage = ', '.join(f'{k}={v}' for k, v in sorted(counts.items())) or 'no assessable captures'
    print(f'\n{site}  {label}  {display}  ({coverage})')
    for match, paths in sorted(evidence.items(), key=lambda item: (-item[0].score, item[0].rule, item[0].detail)):
        print(f'  {match.score:.2f} {match.rule} - {match.detail}')
        if match.rule in REFERENCES:
            print('    Reference: ' + REFERENCES[match.rule])
        for path in paths:
            print('    ' + path)
    for note, affected in notes.items():
        print(f'  Excluded {len(affected)} ({note}); first: {affected[0]}')
    return label, score, coverage


def site_name(host):
    # Historical HTTP mirrors sometimes preserve an explicit default port.
    return host.lower().removesuffix(':80').rstrip('.').removeprefix('www.')


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'Apex and www captures share one verdict, including when either directory is passed alone. Other subdomains keep their own verdicts. '
        f'HIT requires {HIT_SCORE:.2f}; MISS means the available bytes did not reach that threshold. '
        'Scores are heuristic evidence weights. Repeated captures do not increase a score.'))
    parser.add_argument('directory', type=Path, help='collection of HOST/TIMESTAMP directories with optional HOST/meta.json, or one HOST directory')
    parser.add_argument('--domains-file', metavar='FILE', help='only classify these hosts in a collection, one per line (- reads stdin)')
    parser.add_argument('--reference-dump', type=Path, default=REFERENCE_DUMP,
                        help='known reference dump for normalized JavaScript comparisons')
    args = parser.parse_args()
    directory = args.directory.resolve()
    if not directory.is_dir():
        parser.error(f'not a directory: {directory}')
    stamps = timestamps(directory)
    single = bool(stamps) or ((directory.parent / 'meta.json').is_file() and not (directory / 'meta.json').is_file())
    if not single and (directory / 'meta.json').is_file():
        # A host can contain only errors or hashed captures. A legacy root
        # instead contains host subdirectories alongside its combined index.
        single = not any(p.is_dir() and not p.name.startswith('.') and timestamps(p)
                         for p in directory.iterdir() if not p.is_symlink())
    root = directory.parent if single else directory
    selected = {site_name(directory.name)} if single else None
    if args.domains_file is not None:
        if single:
            parser.error('--domains-file requires a collection directory')
        lines = sys.stdin if args.domains_file == '-' else Path(args.domains_file).read_text().splitlines()
        selected = {site_name(line.strip()) for line in lines if line.strip()}
    by_path, extras = read_manifest(root, selected)
    sites = defaultdict(list)
    for folder in root.iterdir():
        site = site_name(folder.name)
        if selected is not None and site not in selected:
            continue
        if folder.name.startswith('.') or folder.is_symlink() or not folder.is_dir():
            continue
        stamps = timestamps(folder)
        if stamps or (single and folder == directory):
            sites[site].extend(stamps)
    hashed = defaultdict(set)
    for host, paths in extras.items():
        site = site_name(host)
        if selected is None or site in selected:
            hashed[site].update(paths)
            sites.setdefault(site, [])
    if not sites and args.domains_file is None:
        parser.error(f'no HOST/TIMESTAMP captures found under {directory}')
    fp = Fingerprints(args.reference_dump)
    if len(fp.messaging_functions) != 2 or len(fp.content) != 4:
        print('Some reference files for normalized JavaScript comparison are missing from ' + str(args.reference_dump), file=sys.stderr)
    results = defaultdict(list)
    print(f'Hit threshold {HIT_SCORE:.2f} (highest single or combined rule per site, including www). MISS is below threshold. UNASSESSED means no usable HTML, CSS or client.')
    for host, stamps in sorted(sites.items()):
        label, score, coverage = report_site(host, captures(sorted(stamps), sorted(hashed[host]), root), by_path, root, fp)
        results[label].append((host, score, coverage))
    if args.domains_file is not None:
        for host in sorted(selected - sites.keys()):
            print(f'\n{host}  UNASSESSED  -  (no local captures)')
            results['UNASSESSED'].append((host, 0, 'no local captures'))
    print('\nFinal classification')
    for label in ('HIT', 'MISS', 'UNASSESSED'):
        print(f'{label} ({len(results[label])})')
        for host, score, coverage in sorted(results[label], key=lambda row: (-row[1], row[0])):
            display = '-' if label == 'UNASSESSED' else f'{score:.2f}'
            print(f'  {display}  {host}  ({coverage})')


if __name__ == '__main__':
    main()
