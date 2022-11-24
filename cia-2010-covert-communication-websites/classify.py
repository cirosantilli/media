#!/usr/bin/env python3
"""Classify archived site captures offline. Run classify.py --help for the layout and metric."""
import argparse
from collections import defaultdict
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from functools import lru_cache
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
CLIENT_VERSION = 6
HIT_SCORE = .85
POLICY = 'heuristic-v14 (highest single or combined rule score, uncalibrated)'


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
    @property
    def directories(self):
        # Many light-scan workers can see their first directory simultaneously.
        if self._directories is None:
            with self.lock:
                if self._directories is None:
                    self._directories = LinkDirectories(self.dump)
        return self._directories

    def __init__(self, dump=REFERENCE_DUMP, relative_to=None):
        self.dump = dump
        self._directories = None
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
                    if result['hit_probability'] is None and (tabs := ajax_tabs(text)):
                        result.update(rule=tabs.rule, hit_probability=tabs.score, assessment=tabs.detail)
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
    'transparent_iframe': 'thefreshnews.com/20091209022355/index.html',
    'css_rss_news_feed': 'athletepro.net/20101229003530/default.css',
    'feed_login_image': 'world-news-source.com/20110210043739/index.html',
    'ajax_tabs': 'www.al-rashidrealestate.com/20101030144531/index.html',
    'flash_servlet_gateway': 'tee-shot.net/20110107045605/iframe.html',
    'css_scroll_layout': 'rowleyworldpost.com/20110207112047/style.css',
    'middle_links_menu': 'world-news-online.net/20101226225311/index.html',
    'numbered_news_feeds': 'purlicue-news.com/20110201122747/index.html',
    'promo_form': 'newsafg.com/20110208063122/index.html?t=1 (unconfirmed)',
    'promo_frameset': 'newsafg.com/20110208063031/index.html (unconfirmed)',
    'psd_page': 'intlnewsmart.com/20110202053432/index.html; webofcheer.com/20110207150839/index.html',
    'psd_page2_grid': 'abbozzo.net/20101228230643/index.html',
    'idea_header_buttons': 'conquermstoday.com/20110207220642/index.html',
    'feeddirect_buttons': 'globaltourist.net/20061126213720/news.html',
    'annotated_wrappage': 'venabucear.com/20090402140341/index.html',
    'annotated_subpages': 'www.24hoursprimenews.com/20090629065757/africa.html',
    'annotated_torso': 'www.ecobeatnews.com/20101114084050/index.html',
    'regional_feed_nav': 'kairuafricanews.com/20110207183512/index.html',
    'world_news_nav': 'cityworldnewsnow.com/20110207135755/index.html',
    'html_applet_cabbase': 'newsworldsite.com/20110208071937/index.html',
    'annotated_feed': 'kickofffootballnews.com/20100512232625/rss_football.html',
    'css_feed_colors': 'outdooractivesports.com/20110202113838/style.css',
    'css_list_chroma': 'worldnewsandent.com/20110210043932/news.css',
    'css_list_comments': 'todaysnewsandweather-ru.com/20110207094721/style.css',
    'css_scroll_copyright': 'electronictechreviews.com/20110128094027/style.css',
    'css_rss_empty_links': 'all-sport-headlines.com/20110207144843/00_darabet.htm',
    'iframe_roll_buttons': 'all-sport-headlines.com/20110207144440/index.html',
    'css_list_descriptors': 'profile-news.com/20110128181809/profile.css',
    'login_applet_registration': 'nouvelles-d-aujourdhuis.com/20090405045548/members.html',
    'nested_feed_style': 'half-court.net/20101229100253/half_pbah.html',
    'css_linkscroll': 'material-science.org/20110828105040/materials.css',
    'textbox_feed': 'material-science.org/20110828104924/index.html',
    'css_scrollbar_3dlight': 'iraniangoalkicks.com/20110202092029/style.css',
    'regional_rss_rollovers': 'fastnews-online.com/20110202145228/index.html',
    'css_bullet': 'starwarsweb.net/20101230033457/force.css',
    'css_bullet_layout': 'capture-nature.com/20110201104831/photo.css',
    'css_layout': 'd-words.com/20110207095308/docnews.css',
    'js_mount_and_init': 'classymotors.net/20110106000954/index.html',
    'servlet_iframe_poll': 'www.sabiostrategies.com/20100127023557/index.html',
    'cgi_placeholders': 'www.worldnewsandent.com/20110208085816/login.html',
    'cgi_login_form': 'www.businessexchangetoday.com/20130904185542/cgi-bin/business.cgi',
    'webmail_servlet_form': 'construction-zones.com/20091130144158/login.html',
}


# Compare the full sequence, including the two colours and list formatting.
# The selector name alone occurs in unrelated feeds.
RSS_NEWS_FEED = """
.rssNewsFeed a:link, .rssNewsFeed a:visited {
    margin: 0; text-decoration: underline; color: #004C87; line-height: 14px;
    font-weight: normal; font-family: Verdana, Geneva, sans-serif; font-size: 0.9em;
}
.rssNewsFeed a:hover, .rssNewsFeed a:active {
    margin: 0; font-weight: normal; text-decoration: underline; color: #2B81B5;
}
.rssNewsFeed ul { margin-top: 16px; margin-left: 5px; }
.rssNewsFeed li { margin-top: 12px; list-style-position: inside; list-style-type: circle; }
"""
RSS_NEWS_FEED_KEY = ''.join(RSS_NEWS_FEED.lower().split())


FEED_STYLE_SEQUENCE = (
    '.style1{font-size:11px}.style4{font-size:9}.style5{font-size:12px;font-weight:bold;}'
    '.style6{font-size:14px;font-weight:bold;}.style7{font-size:12px;font-weight:bold;color:'
)


# The original selector omits the dot before rss_title. Keep the two empty
# link rules too, since the individual Feed2JS class names are common.
RSS_EMPTY_LINKS = re.compile(
    r'\.rss-title,rss_titlea\{font-size:large;margin:0px0;padding:0;margin-bottom:1em;\}'
    r'\.rss-items\{list-style:none;margin:0;padding:0;\}'
    r'\.rss-item\{font-size:1[24]px;margin-bottom:1em;\}'
    r'\.rss-itema:link,\.rss-itema:visited,\.rss-itema:active\{\}\.rss-itema:hover\{\}'
    r'\.rss-date\{font-size:xx-small;\}'
)
SCROLL_COLORS = re.compile(
    r'\.scroll\{filter:chroma\(color=#123456\);' +
    ''.join(r'scrollbar-' + name + r'-color:#[0-9a-f]{6};'
            for name in ('face', 'shadow', 'highlight', '3dlight', 'darkshadow', 'track', 'arrow')) + r'\}'
)


def css_matches(text):
    ordered = [' '.join(c.lower().split()).rstrip('. ') for c in re.findall(r'/\*(.*?)\*/', text, re.S)]
    comments = set(ordered)
    layout = [comment for comment in LAYOUT if comment in comments]
    matches = []
    if BULLET in comments:
        matches.append(Match('css_bullet_layout' if layout else 'css_bullet', .88 if len(layout) >= 2 else .65,
                             'CSS comments: ' + ' | '.join([BULLET, *layout])))
    elif len(layout) >= 3:
        matches.append(Match('css_layout', .65, 'CSS comments: ' + ' | '.join(layout)))
    # profile-news has an extra "wh" colour note before the first descriptor.
    # Preserve repetitions and order within the list block.
    descriptor = 'controls descriptor text for links'
    if 'whole box info' in comments and descriptor in comments:
        for i, comment in enumerate(ordered):
            if comment != 'whole box info':
                continue
            block = [c for c in ordered[i:i+7] if c != 'wh']
            if block[:6] == ['whole box info', descriptor, descriptor, 'item info', 'link on item info', 'red']:
                matches.append(Match('css_list_descriptors', .88, 'Ordered CSS comments: ' + ' | '.join(block[:6])))
                break
            if block[:3] == ['whole box info', descriptor, 'link on item info']:
                matches.append(Match('css_list_comments', .65, 'Ordered CSS comments: ' + ' | '.join(block[:3])))
    rules = re.sub(r'/\*.*?\*/', '', text.lower(), flags=re.S)
    compact = ''.join(rules.split())
    if 'rss_title' in rules and RSS_EMPTY_LINKS.search(compact):
        matches.append(Match('css_rss_empty_links', .65, 'rss_title a without a dot, empty link and hover rules, xx-small RSS date'))
    if (SCROLL_COLORS.search(compact)
            and any('.copyright{font-size:10px;color:#990000;margin-top:0px;}sizeofthecopyrighttext'
                    in ''.join(comment.split()) for comment in comments)):
        matches.append(Match('css_scroll_copyright', .88, 'Chroma #123456 with seven ordered scrollbar colours and commented .copyright rule in #990000'))
    if '.rssnewsfeed' in rules and RSS_NEWS_FEED_KEY in compact:
        matches.append(Match('css_rss_news_feed', .70, 'Four consecutive .rssNewsFeed rules with #004C87 and #2B81B5'))
    # The parser retains the second opening tag as text inside the first style.
    if ('<!--<styletype="text/css"><!--' in compact and 'background-image:url();' in compact
            and FEED_STYLE_SEQUENCE in compact):
        matches.append(Match('nested_feed_style', .90, 'Duplicate style opener, empty background URL and .style1/4/5/6/7 sequence with unitless font-size: 9'))
    if re.search(r'body\{scrollbar-face-color:#[0-9a-f]{6};scrollbar-shadow-color:#ffffff;'
                 r'scrollbar-highlight-color:#ffffff;scrollbar-3dlight-color:#d8d892;'
                 r'scrollbar-darkshadow-color:#ffffff;scrollbar-track-color:#ffffff;'
                 r'scrollbar-arrow-color:#[0-9a-f]{6};?\}', compact):
        matches.append(Match('css_scrollbar_3dlight', .65, 'Seven ordered BODY scrollbar colors with #d8d892 between white highlights and shadows'))
    if re.search(r'\.linkscroll\w*\{position:absolute;filter:chroma\(color=#123456\);'
                 r'width:\d+px;height:\d+px;z-index:1;overflow:auto;[^}]*scrollbar-track-color:#123456\b', compact):
        matches.append(Match('css_linkscroll', .65, 'Absolute linkscroll panel with Chroma, pixel dimensions, z-index:1, overflow:auto and #123456 track'))
    # Both invalid declarations survive in the same selectors across copies.
    if (re.search(r'#container\s*\{[^}]*height\s*:\s*100%\s+auto\s*;', rules)
            and re.search(r'\.scroll\s*\{[^}]*background\s*:\s*#1234\s*;[^}]*scrollbar-arrow-color\s*:\s*#0000000\s*;', rules)):
        matches.append(Match('css_scroll_layout', .88, '#container height 100% auto, .scroll #1234 and seven-zero scrollbar arrow'))
    if ('whole list info' in comments and 'row & description of link' in comments
            and re.search(r'\bchroma\(\s*color\s*=\s*#123456\s*\)', rules)
            and re.search(r'scrollbar-face-color\s*:\s*#123456\b', rules)):
        matches.append(Match('css_list_chroma', .88, 'Both list comments with Chroma(Color=#123456) and matching scrollbar-face-color'))
    if (any(re.fullmatch(r'background-color\s*:\s*#3b433a\s*;\s*border-bottom\s*:\s*double 3px #2f422d\s*;?', c) for c in comments)
            and re.search(r'#infofeed\b|\.wireframemenu\b', rules)):
        matches.append(Match('css_feed_colors', .88, 'Commented #3b433a background and double #2f422d border with the feed/menu selector'))
    return matches


# Use exact URLs in first-occurrence order. A five-link window only finds
# candidates. Check the actual anchors on both pages before scoring.
ABSOLUTE_HREF = re.compile(rb'''\bhref\s*=\s*["'](https?://[^"'\s<>]+)''', re.I)


def link_windows(data):
    if data.count(b'http') < 5:
        return
    urls = list(dict.fromkeys(ABSOLUTE_HREF.findall(data)))
    for i in range(len(urls) - 4):
        yield tuple(urls[i:i + 5])


def directory_links(soup, site):
    links = {}
    for tag in soup.find_all('a', href=True):
        href = tag['href'].strip()
        if not href.lower().startswith(('http://', 'https://')):
            continue
        try:
            host = site_name(urlsplit(href).hostname or '')
        except ValueError:
            continue
        if host and host != site and not host.endswith('.' + site):
            links[href] = host
    return links


class LinkDirectories:
    """Find ordered link directories in historical captures of catalogued sites."""

    def __init__(self, dump):
        dump = self.dump = dump.resolve()
        self.windows = defaultdict(list)
        if not dump.is_dir():
            return
        catalog = json.loads(Path(__file__).with_name('hits.json').read_text())
        known = {site_name(row['host']) for row in catalog}
        paths, _ = read_manifest(dump, known)
        seen = set()
        for path, (_, mime, status, replay) in sorted(paths.items()):
            if status != 200 or (mime != 'text/html' and path.suffix.lower() not in HTML_EXT):
                continue
            if not path.is_relative_to(dump):
                continue
            rel = path.relative_to(dump)
            host = site_name(rel.parts[0])
            if (host not in known or not '2007' <= replay.split('/web/')[1][:4] <= '2013'
                    or not path.is_file() or not path.resolve().is_relative_to(dump)):
                continue
            data = path.read_bytes()
            windows = tuple(link_windows(data))
            if not windows or (host, windows) in seen:
                continue
            seen.add((host, windows))
            for window in windows:
                self.windows[window].append((host, path))

    @lru_cache(maxsize=128)
    def reference(self, host, path):
        return directory_links(BeautifulSoup(path.read_bytes(), 'html.parser'), host)

    def match(self, data, site, soup=None):
        refs = {ref for w in link_windows(data) for ref in self.windows.get(w, ()) if ref[0] != site}
        if not refs:
            return None
        links = directory_links(soup if soup is not None else BeautifulSoup(data, 'html.parser'), site)
        best = None
        for host, path in sorted(refs):
            other = self.reference(host, path)
            common = links.keys() & other.keys()
            if len({links[u] for u in common}) < 5:
                continue
            start, _, run = SequenceMatcher(None, list(links), list(other), autojunk=False).find_longest_match()
            if run < 5:
                continue
            sequence = list(links)[start:start + run]
            if len({links[u] for u in sequence}) < 4:
                continue
            score = .78 if run >= 10 or len(common) >= 20 else .60
            detail = (f'{len(common)} shared URLs, {run} consecutive from {sequence[0]} to {sequence[-1]}, '
                      f'reference {path.relative_to(self.dump)}')
            if best is None or (score, run, len(common)) > best[:3]:
                best = score, run, len(common), detail
        if best:
            score, run, total, detail = best
            rule = 'ordered_links' if score >= .78 or (run >= 6 and total >= 10) else 'directory_overlap'
            return Match(rule, score, detail)


def flash_gateway_matches(soup):
    for obj in soup.find_all('object'):
        params = {p.get('name', '').lower(): p.get('value', '').strip() for p in obj.find_all('param')}
        movie, gateway = params.get('movie', ''), params.get('flashvars', '')
        if not (re.fullmatch(r'[\w.-]+\.swf', movie, re.I)
                and re.fullmatch(r'gatewayUrl=/?servlet/[\w-]+', gateway, re.I)):
            continue
        duplicate = obj.find('embed', src=movie, flashvars=gateway)
        strong = duplicate is not None and params.get('wmode', '').lower() == 'transparent'
        yield Match('flash_servlet_gateway', .90 if strong else .70,
                    f'{movie}, {gateway}' + (' repeated in transparent embed' if strong else ''))


def frame_matches(soup):
    # Four February 2011 archives share this template. No established hit
    # links the form to the other families, so report it for review only.
    for frameset in soup.find_all('frameset'):
        rows = frameset.get('rows', '').replace(' ', '')
        frames = frameset.find_all('frame', recursive=False)
        if rows in ('*,50', '50,*') and len(frames) == 2:
            i = 0 if rows.startswith('50') else 1
            if (frames[i].get('src') == '?t=1' and
                    re.match(r'https?://', frames[1-i].get('src', ''), re.I)):
                yield Match('promo_frameset', .45, 'External page with a 50px ?t=1 frame')
    for form in soup.find_all('form'):
        if (form.get('method', '').lower() == 'post'
                and re.fullmatch(r'https://[\w.-]+/\?cid=[a-f0-9]{4}&t=1', form.get('action', ''), re.I)
                and {'promo', 'pos'} <= {i.get('name') for i in form.find_all('input')}
                and form.find('input', type='submit', onclick=re.compile(r'doClick\(this,\s*60,\s*true\)'))):
            yield Match('promo_form', .75, 'promo and pos, HTTPS cid/t=1 and doClick(this,60,true); unconfirmed group')


def feed_menu_match(soup):
    labels = iter(('cbc', 'euronews', 'google news', 'reuters', 'bbc', 'cnn'))
    expected = next(labels)
    for a in soup.find_all('a', target='news', href=re.compile(r'^newsfeed\d\d\.html$')):
        if expected == 'cbc' and a['href'] != 'newsfeed02.html':
            continue
        if a.get_text(strip=True).lower().startswith(expected):
            expected = next(labels, None)
            if expected is None:
                return Match('numbered_news_feeds', .70, 'CBC at newsfeed02.html, then EuroNews, Google News, Reuters, BBC and CNN targeting news')


LOGIN_RULES = {'hosting_cgi_link', 'shared_host_cgi_link', 'shared_host_login_link',
               'doteasy_account_link', 'merchantquest_x_link', 'maydan_link'}
TEMPLATE_RULES = {'css_bullet', 'css_bullet_layout', 'ordered_links', 'numbered_news_feeds', 'middle_links_menu',
                  'idea_header_buttons', 'feeddirect_buttons'}
# Highest score first, since combined_match returns the first qualifying pair.
COMBINATIONS = (
    ({'jar_meter_code'}, {'css_bullet_layout'}, 'meter_with_css', .90),
    ({'textbox_feed'}, {'css_linkscroll'}, 'textbox_feed_with_css', .88),
    ({'iframe_roll_buttons'}, {'css_rss_empty_links'}, 'iframe_roll_with_rss', .88),
    ({'feed_login_image'}, {'css_rss_news_feed'}, 'feed_login_with_css', .87),
    (LOGIN_RULES, TEMPLATE_RULES, 'login_with_template', .87),
    ({'regional_rss_rollovers'}, {'css_scrollbar_3dlight'}, 'regional_rss_with_css', .86),
)
DATED_RULES = {rule for left, right, _, _ in COMBINATIONS for rule in left | right}


def combined_match(captures):
    """Require independent evidence from the same site and period."""
    dated = []
    for rule, stamp, path in captures:
        if rule not in DATED_RULES:
            continue
        try:
            when = datetime.strptime(stamp, '%Y%m%d%H%M%S')
        except (TypeError, ValueError):
            continue
        dated.append((when, rule, path))
    dated.sort()
    for left, right, name, score in COMBINATIONS:
        # The closest cross-group pair must be adjacent after filtering.
        eligible = [item for item in dated if item[1] in left or item[1] in right]
        for (start, first, a), (end, second, b) in zip(eligible, eligible[1:]):
            if (first in left) != (second in left) and end - start <= timedelta(days=31):
                return Match(name, score, f'{first} and {second} within 31 days'), list(dict.fromkeys((a, b)))
    return None


def meter_layout_match(captures):
    """Retain the meter-only API for older scanner copies."""
    return combined_match(item for item in captures if item[0] in ('jar_meter_code', 'css_bullet_layout'))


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
LAYOUT_MARKUP = re.compile(r'_roll\.jpg|iframe\.html|rssNewsFeed|middle_links|ends?_wrappage|ends_subpages|torsocontainer|rss_english_news_africa|rssfeedtitle|AP\s+Top\s+Headlines|p\.feeddirect\.com/page|images/textbox\.jpg|_rss_news\.html', re.I)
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


SWAP_IMAGE = re.compile(r"""MM_swapImage\(\s*['"][^'"]+['"]\s*,\s*['"]['"]\s*,\s*['"]([^'"]+)['"]""", re.I)


def rollover_buttons(soup, suffix):
    """Count distinct navigation images paired with their actual hover images."""
    buttons = set()
    for link in soup.find_all('a', href=True, onmouseover=True):
        swap = SWAP_IMAGE.search(link['onmouseover'])
        if not swap:
            continue
        for image in link.find_all('img', src=True):
            src = image['src'].lower()
            if src.endswith('_btn.jpg') and src[:-4] + suffix + '.jpg' == swap[1].lower():
                buttons.add(src)
    return len(buttons)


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
        if (stem.lower() == 'idea' and soup.find('img', width='800', src=re.compile(r'(?:^|/)index_header\.jpg$', re.I))
                and (count := rollover_buttons(soup, '_rollover')) >= 3):
            yield Match('idea_header_buttons', .78, f'idea.psd, 800px index_header.jpg and {count} _btn_rollover.jpg buttons')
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


# The old sites vary the pixel dimensions, but preserve even the attribute
# order. Match real elements only, excluding example code and comments.
FRAME_ATTRS = ('src', 'width', 'height', 'scrolling', 'frameborder', 'marginwidth', 'marginheight', 'allowtransparency')


ROLL_FRAME_ATTRS = ('name', 'src', 'width', 'height', 'frameborder', 'framespacing', 'marginheight', 'marginwidth', 'scrolling')


def feed_layout_matches(soup):
    for frame in soup.find_all('iframe', src=re.compile(r'\.htm$', re.I)):
        if (tuple(frame.attrs) != ROLL_FRAME_ATTRS or frame['scrolling'].lower() != 'yes'
                or any(frame[k] != '0' for k in ('frameborder', 'framespacing', 'marginheight', 'marginwidth'))
                or not all(frame[k].isdigit() for k in ('width', 'height'))):
            continue
        feeds = set()
        for link in soup.find_all('a', target=frame['name'], href=re.compile(r'\.htm$', re.I), onmouseover=True):
            swap = SWAP_IMAGE.search(link['onmouseover'])
            image = link.find('img', src=re.compile(r'^images/[^/]+\.jpg$', re.I))
            if swap and image and swap[1].lower() == image['src'][:-4].lower() + '_roll.jpg':
                feeds.add(link['href'])
        if len(feeds) >= 3:
            yield Match('iframe_roll_buttons', .65, f"{len(feeds)} _roll.jpg buttons targeting {frame['name']} with ordered zero border, spacing and margins")
    for frame in soup.find_all('iframe', src='iframe.html'):
        if (tuple(frame.attrs) == FRAME_ATTRS and frame['scrolling'].lower() == 'no'
                and frame['frameborder'] == frame['marginwidth'] == frame['marginheight'] == '0'
                and frame['allowtransparency'].lower() == 'true'
                and all(re.fullmatch(r'[1-9][0-9]{0,3}', frame[k]) for k in ('width', 'height'))):
            yield Match('transparent_iframe', .88,
                        f"iframe.html {frame['width']}x{frame['height']} with ordered scrolling, border, margins and transparency")
    if not any(box.find('script', src=re.compile(r'feed2js\.php', re.I))
               for box in soup.find_all(class_='rssNewsFeed')):
        return
    for link in soup.find_all('a', href=True):
        if (link.get('title', '').lower() == 'login'
                and link.find('img', alt=re.compile('^login$', re.I), src=re.compile(r'(?:^|/)secure\.jpg$', re.I))):
            yield Match('feed_login_image', .65, 'Feed2JS in .rssNewsFeed with secure.jpg Login link to ' + link['href'])


def layout_matches(soup):
    comments = {' '.join(c.lower().split()) for c in soup.find_all(string=lambda node: isinstance(node, Comment))}
    matches = list(feed_layout_matches(soup))
    for cell in soup.find_all('td', background='images/textbox.jpg'):
        panel = cell.find('div', id='Layer1', class_=re.compile(r'^linkscroll\w*$', re.I))
        if panel and panel.find('script', src=re.compile(r'//www\.feed2js\.org//feed2js\.php\?', re.I)):
            matches.append(Match('textbox_feed', .70, 'images/textbox.jpg cell with Layer1 linkscroll panel and double slash Feed2JS URL'))
            break
    frames = {frame['name'] for frame in soup.find_all('iframe', attrs={'name': True})}
    feeds = set()
    for link in soup.find_all('a', href=re.compile(r'_rss_news\.html$', re.I)):
        stem = link['href'].lower().removesuffix('_rss_news.html')
        rollover = link.get('onmouseover', '').lower()
        image = link.find('img', src=True)
        if (link.get('target') in frames and 'mm_swapimage(' in rollover
                and f'images/{stem}_over.' in rollover and image
                and image['src'].lower() in (f'images/{stem}.gif', f'images/{stem}.jpg')):
            feeds.add(stem)
    if len(feeds) >= 4:
        matches.append(Match('regional_rss_rollovers', .60, f'{len(feeds)} _rss_news.html links targeting iframes with matching image and _over rollover names'))
    if (soup.find('script', src=re.compile(r'^(?:https?:)?//p\.feeddirect\.com/page\?', re.I))
            and (count := rollover_buttons(soup, '_over')) >= 3):
        matches.append(Match('feeddirect_buttons', .70, f'FeedDirect news script and {count} _btn_over.jpg buttons'))
    if soup.find('iframe', attrs={'name': 'middle_links', 'src': 'links_home.html'}):
        links = {a['href'] for a in soup.find_all('a', target='middle_links',
                                                 href=re.compile(r'^links_[a-z_]+\.html$'))}
        if 'links_home.html' in links and len(links) >= 5:
            matches.append(Match('middle_links_menu', .70,
                                 f'{len(links)} links_*.html pages targeting the middle_links iframe at links_home.html'))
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
DOTEASY_ACCOUNT = re.compile(r'https://dprhcp\d+\.doteasy\.com/~[\w-]+/[\w-]+\.(?:php|html?)(?:$|[?#])', re.I)
SHARED_HOST_LINK = re.compile(
    r'(?:https?:)?//(?:[\w.-]+\.(?:ixwebhosting\.com|hostexcellence\.com|accu-find\.com|safesecureweb\.com|'
    r'securewebsession\.com|hrwebservices\.net|doteasy\.com|hostassured\.com|ixsecure\.com)|secure-cart\.net|sslserver\.com)(?::\d+)?/', re.I)
HOSTING_CGI_LINK = re.compile(
    r'(?:https?:)?//[\w.-]+\.c\d+\.(?:ixwebhosting|hostexcellence|ixsecure)\.com/cgi-bin/[\w-]+\.cgi(?:$|[?#])', re.I)
SHARED_ACCOUNT_CGI = re.compile(
    r'https://(?:'
    r'secure\d+\.accu-find\.com/[\w-]+-bin/'
    r'|sslserver\.com/(?:[\w-]+\.)+[a-z]+/cgi-bin/'
    r'|(?:www\d+\.safesecureweb\.com|secure\d+\.securewebsession\.com|host\.hostassured\.com)/[\w.-]+/cgi-bin/'
    r'|(?:securehost\d+\.hrwebservices\.net|secure-cart\.net)/~[\w-]+/cgi-bin/'
    r')[\w-]+\.cgi(?:$|[?#])', re.I)
SHARED_ACCOUNT_PAGE = re.compile(
    r'https://[\w.-]+\.c\d+\.(?:ixwebhosting|hostexcellence)\.com/(?:chat|register)\.(?:html?|php)(?:$|[?#])', re.I)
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
            if archive and code and tag.find_parent(id='login'):
                info = soup.find(id='login_info')
                if info and info.find('a', href=re.compile(r'^(?:\./)?error\.html$', re.I)):
                    matches.append(Match('login_applet_registration', .87,
                                         f'{archive[0]} ({code}) with MAYSCRIPT in #login and #login_info linking to error.html'))
            if (archive and re.fullmatch(r'(?:[\w$]+\.)+[\w$]+', code.removesuffix('.class')) and len(params) == 1
                    and params[0].get('name', '').lower() == 'cabbase'
                    and params[0].get('value', '').strip().lower() == archive[1].lower() + '.cab'):
                size = (tag.get('width'), tag.get('height'))
                specific = size == ('250', '175') and re.fullmatch(r'[\w$]+\.applet\.[\w$]+', code.removesuffix('.class'))
                matches.append(Match('html_applet_cabbase', .88 if specific else .78,
                                     f'{code}, {archive[0]} and matching CABBASE with MAYSCRIPT' + (' at 250x175' if specific else '')))
    return matches


def ajax_tabs(text):
    # This identifies navigation code. Keep it out of the rules
    # that promote a site on the strength of a shared-host login.
    if '.delegate(' not in text or 'li.selected' not in text:
        return None
    # Require the three operations inside the same short handler, followed
    # by a click on the initially selected link.
    for handler in re.finditer(r"\.delegate\('a',\s*'click',\s*function\(e\)\s*\{([^{}]{1,600})\}\);"
                               r"\s*\$\([^;]{0,80} li\.selected a'\)\.click\(\)", text.replace('"', "'")):
        body = handler[1]
        if ("$(this).parent().addClass('selected').siblings().removeClass('selected')" in body
                and 'e.preventDefault()' in body and ".load($(this).attr('href'))" in body):
            return Match('ajax_tabs', .65, 'Delegated tab clicks, selected siblings, load from href and automatic initial click')


def html_evidence(data, soup=None, *, fp=None, site=None):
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
    if site and fp and data.count(b'http') >= 5:
        directory = fp.directories.match(data, site_name(site), soup)
        if directory:
            matches.append(directory)
    layout = LAYOUT_MARKUP.search(text)
    psd = PSD_EXPORT.search(text)
    if (markers['jar'] or layout or psd or SHARED_HOST_LINK.search(text)
            or re.search(r'\.delegate\(|members?\.html|<form\b|<frameset\b|gatewayUrl=|newsfeed02\.html|\bdisplayDiv\s*=|/servlet/|<style\b|merchantquest\.net', text, re.I)):
        if soup is None:
            soup = BeautifulSoup(data, 'html.parser')
        if 'gatewayurl=' in text.lower():
            matches.extend(flash_gateway_matches(soup))
        matches.extend(frame_matches(soup))
        if 'newsfeed02.html' in text and (feed := feed_menu_match(soup)):
            matches.append(feed)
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
        sources = [tag.get_text() for tag in soup.find_all('script')]
        for source in sources:
            if tabs := ajax_tabs(source):
                matches.append(tabs)
                break
        scripts = '\n'.join(sources)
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
            if (link.get('target') == '_parent' and href.lower().startswith('https://')
                    and href.lower().endswith(('/members.html', '/today.cgi'))
                    and link.get_text(strip=True) == 'ميدان'):
                matches.append(Match('maydan_link', .45, 'ميدان targets _parent at ' + href))
            if DOTEASY_ACCOUNT.match(href):
                matches.append(Match('doteasy_account_link', .55, href))
            elif HOSTING_CGI_LINK.match(href):
                matches.append(Match('hosting_cgi_link', .65, href))
            elif SHARED_ACCOUNT_CGI.match(href):
                matches.append(Match('shared_host_cgi_link', .55, href))
            elif SHARED_ACCOUNT_LOGIN.match(href):
                matches.append(Match('shared_host_login_link', .50, href))
            elif SHARED_ACCOUNT_PAGE.match(href):
                matches.append(Match('shared_host_chat_or_registration', .40, href))
            merchantquest = MERCHANTQUEST_LINK.match(href.strip())
            if merchantquest:
                # FutureQuest documented x<customer>.merchantquest.net for shared HTTPS.
                subdomains = merchantquest['subdomains'].lower().removeprefix('www.')
                if re.fullmatch(r'x[a-z0-9-]+\.', subdomains):
                    matches.append(Match('merchantquest_x_link', .35, href))
                else:
                    matches.append(Match('merchantquest_link', .30, href))
    return markers, list(dict.fromkeys(matches)), None


def classify_html(data, *, collect_matches=None, fp=None, site=None):
    """The scanner also needs the parsed homepage to extract links."""
    soup = BeautifulSoup(data, 'html.parser')
    markers, matches, excluded = html_evidence(data, soup, fp=fp, site=site)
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


def inspect_capture(path, metadata, fp, site=None):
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
        _, matches, excluded = html_evidence(path.read_bytes(), fp=fp, site=site)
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
            kind, matches, note = inspect_capture(path, metadata, fp, site)
        except (OSError, UnicodeError) as error:
            kind, matches, note = None, [], str(error)
        if kind:
            counts[kind] += 1
        if note:
            notes[note].append(rel)
        for match in matches:
            evidence[match].append(rel)
            if match.rule in DATED_RULES:
                stamp = (metadata[3].split('/web/', 1)[1][:14] if metadata[3] else rel.split('/')[1])
                dated.append((match.rule, stamp, rel))
    combined = combined_match(dated)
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
                        help='known reference dump for JavaScript and ordered link comparisons')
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
