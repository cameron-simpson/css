#!/usr/bin/env python3

''' Facilities for site maps: `SiteMap`, `SiteEntity`, `SiteEntityWidget`, `SiteMapCommand`.

    # Writing a site map module

    because of the way classes reference each other a site map
    module should define things in this order:
    - the `SiteMap` subclass
    - the `SiteEntity` subclasses
    - any `SiteEntityWidget` subclasses
    - any `SiteMapCommand`
'''

from abc import ABC, abstractmethod
from collections import ChainMap, defaultdict, namedtuple
from dataclasses import dataclass
from datetime import date, datetime
from fnmatch import fnmatch
from functools import cached_property, partial
from getopt import GetoptError
from itertools import chain, zip_longest
import json
from os.path import abspath
import re
import sys
from tempfile import NamedTemporaryFile
import textwrap
from threading import Semaphore, Thread
import time
from types import SimpleNamespace as NS
from typing import Any, Callable, Collection, Generator, Iterable, Mapping, Optional, Self, Sequence
from uuid import UUID

from bs4 import BeautifulSoup
from bs4.element import Tag as BS4Tag
from icontract import require
from mitmproxy.flow import Flow
import requests
from typeguard import typechecked
from urllib.parse import urljoin

from cs.binary import bs
from cs.bs4utils import printt_soup, Widget
from cs.cmdutils import BaseCommand, popopts, vprint, vvprint
from cs.context import Ambient
from cs.deco import (
    attr, decorator, default_params, fmtdoc, OBSOLETE, promote, Promotable,
    uses_verbose, with_
)
from cs.feeds import ATOM_CONTENT_TYPE, RSS_CONTENT_TYPE, FeedEntryMixin, FeedPerson
from cs.fileutils import atomic_filename
from cs.imageutils import SixelImageString
from cs.lex import (
    cutprefix, FormatableMixin, FormatAsError, get_nonwhite, lc_, printt, r, s,
    skipwhite
)
from cs.logutils import warning, vvwarning
from cs.mappings import mapped_property
from cs.obj import NoAttrs, public_subclasses, Refreshable
from cs.pfx import Pfx, pfx, pfx_call, pfx_method
from cs.py.func import funccite
from cs.progress import progressbar
from cs.queues import IterableQueue, ListQueue
from cs.resources import MultiOpenMixin, RunState, uses_runstate
from cs.rfc2616 import (
    content_encodings, content_length, content_type, datetime_from_http_date
)
from cs.seq import get0, not_none, ReIterable, unrepeated
from cs.sqltags import SQLTags
from cs.tagged import Entity, Entities, ScanData, uses_scandata
from cs.tagset import BaseTagSets, TagSet, ZonedTypes
from cs.threads import pmap, NRLock
from cs.trace import Trace
from cs.units import BINARY_BYTES_SCALE
from cs.upd import print, run_task
from cs.urlutils import URL


# The default HTML parser to use with BeautifulSoup.
BS4_PARSER_DEFAULT = 'html5lib'  ## 'lxml'  # vs eg 'html5lib'

debug_fs_counts = False

def default_Pilfer():
  ''' Obtain the ambient `Pilfer` instance via a late import.
  '''
  from .pilfer import Pilfer
  P = Pilfer.default()
  if P is None:
    P = Pilfer()
  return P

@decorator
def uses_pilfer(func):
  ''' Set the optional `P:Pilfer` parameter via a late import.
  '''

  def func_with_Pilfer(*a, P: "Pilfer" = None, **kw):
    if P is None:
      P = default_Pilfer()
    with P:
      return func(*a, P=P, **kw)

  return func_with_Pilfer

@decorator
def pagemethod(method):
  ''' A decorator for `SiteEntity` methods whose names have the form
      *action*`_`*name*`page` to provide a default URL for the flowstate
      parameter from `self.`*nom*`page_url`.

      Note that the optional `flowstate` parameter must be the first
      positional parameter after `self`.

      This allows method definitions like:

          @pagemethod
          def grok_sitepage(self, flowstate: FlowState):

      so that the method can be called directly on the entity
      without providing a URL.

      This decorator also applies the `@promote` decorator.
  '''
  _, pagename = method.__name__.split('_', 1)
  if not pagename.endswith('page') or len(pagename) == 4:
    raise ValueError(
        f'cannot derive default page attribute name from {method.__name__=},'
        ' which should end in _*nom*page, such as scan_sitepage'
    )
  promoting_method = promote(method)

  def with_flowstate(self, flowstate: Optional[FlowState] = None, *a, **kw):
    if flowstate is None:
      flowstate = getattr(self, f'{pagename}_url')
    return promoting_method(self, flowstate, *a, **kw)

  return with_flowstate

def parse_img_srcset(srcset, offset=0) -> Mapping[str, list[str]]:
  ''' Parse an `IMG` tag `srcset` attribute into a mapping of URL to conditions.
  '''
  mapping = defaultdict(list)
  offset = skipwhite(srcset, offset)
  while offset < len(srcset):
    url, offset = get_nonwhite(srcset, offset)
    offset = skipwhite(srcset, offset)
    try:
      condition, srcset = srcset[offset:].split(',', 1)
      offset = skipwhite(srcset)
    except ValueError:
      condition = srcset[offset:].rstrip()
      offset = len(srcset)

    mapping[url].append(condition)
  return mapping

class URLPatternMatchError(ValueError):
  ''' A subclass of `ValueError` for failure to match a `URLPattern`.
  '''

@dataclass
class URLPattern(Promotable):
  ''' A class for matching a `URL` against a `(hostname_fnmatch,url_regexp)` pair.
  '''

  path_pattern: str
  hostname_fnmatch: Sequence[str] | str | None = None

  class Converter:

    @typechecked
    def __init__(
        self,
        match_re: str | re.Pattern,
        from_str: Callable[str, Any],
        to_str: Callable[Any, str],
    ):
      if isinstance(match_re, str):
        match_re = re.compile(match_re)
      self.match_re = match_re
      self.from_str = from_str
      self.to_str = to_str

    def __repr__(self):
      return f'{self.__class__.__name__}({self.match_re},{self.from_str}->{self.to_str})'

  # converter specifications, a mapping of name -> (re,convert,deconvert)
  CONVERTERS = {
      # the default stops at / or &
      '':
      Converter(r'[^/?&]+', str, str),
      '*':
      Converter(r'[^/?&]*', str, str),
      '**':
      Converter(r'.*', str, str),
      # a nonnegative integer
      'int':
      Converter(r'0|[1-9]\d*', int, str),
      'lc_':
      Converter(r'[^/&A-Z]+', str, lc_),
      'isodate':
      Converter(r'\d{4}-\d\d-\d\d', date.fromisoformat, str),
      'uuid':
      Converter(
          r'[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}', UUID, str
      ),
      'wordpath':
      Converter(r'\w+(/\w+)*', str, str),
      'ANY':
      Converter(r'.*', str, str),
  }

  class ParsedPattern(namedtuple('ParsedPattern',
                                 'pattern parts placeholders'), Promotable):

    # a <converter:name> placeholder
    PLACEHOLDER_re = re.compile(
        r'<((?P<converter>([a-zA-Z][a-zA-Z0-9_]*|\*)):)?(?P<name>[a-z_][a-z0-9_]*)>'
    )

    @classmethod
    def from_str(cls, pattern: str, converters=None):
      ''' Parse `pattern` as a `weukzeug`-like pattern, but simpler.
          Return a `ParsedPattern` where `.parts` is a
          list of the pattern components and `.placeholders` is a
          mapping of placeholder name to a `URLPattern.Converter`
          instance.
      '''
      if converters is None:
        converters = URLPattern.CONVERTERS
      parts = []
      placeholders = {}
      offset = 0
      while offset < len(pattern):
        with Pfx("offset %d", offset):
          if pattern.startswith('<', offset):
            m = cls.PLACEHOLDER_re.match(pattern, offset)
            if m is None:
              raise ValueError(
                  f'expected placeholder at {offset=}, found {pattern[offset:]!r}'
              )
            matched = m.groupdict()
            name = matched['name']
            converter_name = m.group('converter') or ''
            converter = converters[converter_name]
            if name in placeholders:
              raise ValueError(f'repeated definition of <{name=}>')
            placeholders[name] = converter
            parts.append((name, converter))
            offset = m.end()
          else:
            nextpos = pattern.find('<', offset)
            if nextpos == -1:
              nextpos = len(pattern)
            else:
              assert nextpos > offset
            parts.append(pattern[offset:nextpos])
            offset = nextpos
      return cls(pattern=pattern, parts=parts, placeholders=placeholders)

  def __post_init__(self):
    ''' Parse the pattern immediately for validation purposes.
    '''
    self._parsed = self.ParsedPattern.from_str(self.path_pattern)

  def __repr__(self):
    return f'{self.__class__.__name__}:{self.short}'

  @property
  def short(self):
    return f'{self.hostname_fnmatch}/{self.path_pattern}'

  @classmethod
  def from_str(cls, pattern: str):
    if pattern.isupper():
      raise ValueError(
          f'cannot promote {pattern!r} to URLPattern, looks like an HTTP METHOD name'
      )
    if '/' in pattern:
      # just match the path with a regexp
      if not pattern.startswith('/'):
        # llow anything before the text
        pattern = f'/<*:preamble>{pattern}'
      hostname_fnmatch = None
      path_pattern = pattern
    else:
      # just match the hostname with a glob
      hostname_fnmatch = pattern
      path_pattern = None
    return cls(hostname_fnmatch, path_pattern)

  @cached_property
  def pattern_re(self):
    ''' The compiled regular expression from `self._parts`.
    '''
    re_s = ''.join(
        (
            re.escape(part) if isinstance(part, str) else
            f'(?P<{part[0]}>{part[1].match_re.pattern})'
        ) for part in self._parsed.parts
    )
    return pfx_call(re.compile, re_s)

  def url_path_for(self, fields: Mapping[str, Any]):
    ''' Return the URL path derived from `fields`, a mapping from
        placeholder names to values which might typically be a `SiteEntity`.
    '''
    subpaths = []
    for part in self._parsed.parts:
      if isinstance(part, str):
        subpaths.append(part)
      else:
        name, converter = part
        value = fields.get(name)
        if value is None:
          value = getattr(fields, name, '')
        value_s = converter.to_str(value)
        try:
          vaule2 = converter.from_str(value_s)
        except ValueError as e:
          warning(
              "url_path_for: fields[%r]=%s does not round trip via %s: %s",
              name, r(value), s(converter), e
          )
        subpaths.append(value_s)
    return ''.join(subpaths)

  @Trace
  @promote
  def match(
      self,
      url: URL,
      extra: Mapping | None = None,
      *,
      T: Trace,
  ) -> dict | None:
    ''' Compare `url` against this pattern.
        Return `None` on no match.
        Return the regexp `groupdict()` on a match.
    '''
    T(f'URLPattern.natch url={url.short}')
    PR = lambda *a: vvprint(f'match {url.short} vs {self}:', *a)
    if url.hostname is not None and self.hostname_fnmatch is not None:
      fnmatches = (
          (self.hostname_fnmatch,)
          if isinstance(self.hostname_fnmatch, str) else self.hostname_fnmatch
      )
      for fnm in fnmatches:
        if fnmatch(url.hostname, fnm):
          break
      else:
        # hostname mismatch
        PR(f'REJECT on {self.hostname_fnmatch=} vs {url.hostname=}')
        T(f'FAILED {url.hostname=} match against {fnmatches=}')
        return None
    if self.path_pattern is None:
      # no pattern, accept and return empty match dict
      PR('MATCH, no path_pattern')
      return {}
    qpath = url.path
    if url.query:
      qpath = f'{qpath}?{url.query}'
    # first try /path?query
    PR(f'TRY {self.pattern_re=} vs {qpath=}')
    T('TRY {qpath=} .match {self.pattern_re=}')
    m = self.pattern_re.match(qpath)
    if m is None and qpath != url.path:
      # otherwise try /path
      PR(f'TRY {self.pattern_re=} vs {url.path=}')
      T('TRY {url.path=} .match {self.pattern_re=}')
      m = self.pattern_re.match(url.path)
    if m is None:
      PR("REJECT, neither matches")
      T("FAILED pattern_re match")
      return None
    if m.end() < len(url.path):
      PR(f'REJECT, {m.end()=} < {len(url.path)=}')
      T(f'FAILED, {m.end()=} < {len(url.path)=}')
      return None
    # return the public named matches (excludes _* names)
    PR('MATCH, return groupdict')
    T(f'MATCHED {m.groupdict()=}')
    return {k: v for k, v in m.groupdict().items() if not k.startswith('_')}

  @classmethod
  def promote(cls, obj):
    ''' Promote `obj` to `URLPattern`:
        - `SiteEntity` subclass: use `obj.pattern()`
        - str:UPPERCASE: rejected, should be a method test
        - str:no-slashes: hostname_fnmatch
        - str:with-slashes: path-pattern
        - `re.Pattern` -> path regexp
        - `(hostname_fnmatch,path-pattern|url_regexp)` 2-tuples
    '''
    if isinstance(obj, cls):
      return obj
    if isinstance(obj, str):
      return cls.from_str(obj)
    if isinstance(obj, type) and issubclass(obj, SiteEntity):
      # a SiteEntity - use its URLPattern
      ptn = SiteEntity.pattern()
      if ptn is None:
        raise TypeError(
            f'cannot promote SiteEntity subclass {obj} to URLPattern: no SITEPAGE_URL_PATTERN?'
        )
      return ptn
    if isinstance(obj, re.Pattern):
      # regexp -> path regexp
      hostname_fnmatch, path_pattern = None, obj
    else:
      if isinstance(obj, str):
        return cls.from_str(obj)
      try:
        hostname_fnmatch, path_pattern = obj
      except (TypeError, ValueError):
        return super().promote(obj)
    # obj is a 2-tuple of (hostname_fnmatch,path_pattern)
    return cls(hostname_fnmatch=hostname_fnmatch, path_pattern=path_pattern)

@dataclass
class URLMatcher(Promotable):
  ''' A class for matching a `URL` against a `(hostname_fnmatch,url_regexp)` pair.
  '''

  hostname_fnmatch: str | None
  url_regexp: str

  @classmethod
  def from_str(cls, url_regexp):
    return cls(hostname_fnmatch=None, url_regexp=url_regexp)

  @classmethod
  def from_tuple(cls, spec):
    hostname_fnmatch, url_regexp = spec
    return cls(hostname_fnmatch=hostname_fnmatch, url_regexp=url_regexp)

  @cached_property
  def url_re(self):
    with Pfx('url_re( %s )', self.url_regexp):
      return re.compile(self.url_regexp)

  @promote
  def match(
      self,
      url: URL,
      extra: Mapping | None = None,
  ) -> dict | None:
    ''' Compare `url` against this matcher.
        Return `None` on no match.
        Return the regexp `groupdict()` on a match.
    '''
    if self.hostname_fnmatch is not None and not fnmatch(
        url.hostname, self.hostname_fnmatch):
      return None
    m = self.url_re.match(url.path)
    if m is None:
      return None
    return m.groupdict()

  @classmethod
  def promote(cls, obj):
    ''' Promote `obj` to `URLMatcher`:
        - `(hostname_fnmatch,url_regexp)` 2-tuples
        - `url_regexp` strings
    '''
    if isinstance(obj, cls):
      return obj
    try:
      hostname_fnmatch, url_regexp = obj
    except (TypeError, ValueError):
      return super().promote(obj)
    return cls(hostname_fnmatch=hostname_fnmatch, url_regexp=url_regexp)

class FlowState(NS, MultiOpenMixin, FormatableMixin, Promotable):
  ''' An object with some resemblance to a `mitmproxy` `Flow` object
      with various utility properties and methods.
      It may be initialised from lesser objects such as just a URL.

      This is intended as a common basis for working in a `mitmproxy`
      flow or from outside via the `requests` package.

      Note that its `.request` and `.response` objects might be from `mitmproxy`
      or from `requests`, so they are mostly useful for their headers.

      However, the various `FlowState` attributes and properties
      are based around the `mitmproxy` `Response` attributes:
      https://docs.mitmproxy.org/stable/api/mitmproxy/http.html#Response
      In particular the `.content` and so forth are different from
      those of `requests.Response.content`.
  '''

  # Shared count of the existing FlowState instance
  # raised by __init__, lowered by __del__.
  # Used to look for leaking FlowSTate references.
  nfs = 0

  @fmtdoc
  @promote
  def __init__(self, url: URL, *, method: str | None = None, **ns_kw):
    ''' Initialise `self` from the keyword parameters.

        Accepted parameters:
        - `bs4parser`: the desired BeautifulSoup parser,
          default from `{BS4_PARSER_DEFAULT==}`.
        - `flow`: a `mitmproxy` `Flow` instance
        - `method`: the HTTP method to be used for requests, default `"GET"`
        - `request`: a `Request` instance
        - `response`: a `Response` instance
        - `url`; a URL

        The end result is that we have `.flow`, `.request`,
        `.response` and `.url` attributes, which may be `None`
        if omitted.
        Some of these have computed defaults if omitted:
        - `.request` and `.response` are obtained from `.flow`
        - `.url` is obtained from `.request.url`
    '''
    if debug_fs_counts:
      FlowState.nfs += 1
      vprint("FlowStates += 1 ->", FlowState.nfs)
    if method is None:
      method = 'GET'
    elif not method.isupper():
      raise ValueError(
          f'invalid {method=}, require an UPPERCASE HTTP method name'
      )
    super().__init__(url=url, method=method, **ns_kw)
    extra_attrs = self.__dict__.keys() - (
        'bs4parser',
        'flow',
        'method',
        'request',
        'response',
        'url',
    )
    if extra_attrs:
      raise ValueError(f'unexpected attributes supplied: {extra_attrs}')

  def __str__(self):
    attr_listing = ",".join(
        f'{attr}={value}' for attr, value in self.__dict__.items()
    )
    return f'{self.__class__.__name__}({attr_listing})'

  __repr__ = __str__

  def __enter_exit__(self):
    ''' Run both the inherited context managers.
    '''
    with self.session:
      for _ in zip_longest(MultiOpenMixin.__enter_exit__(self),):
        yield

  def __del__(self):
    ''' Close `self.response` on delete.
    '''
    if debug_fs_counts:
      FlowState.nfs -= 1
      vprint("FlowStates -= 1 ->", FlowState.nfs)
    rsp = self.__dict__.get('response')
    if rsp is not None:
      try:
        rsp_close = rsp.close
      except AttributeError as e:
        warning("no .close for %s", r(rsp))
      else:
        rsp_close()

  # NB: no __getattr__, it preempts @cached_property

  def as_URL(self) -> URL:
    ''' Return the `URL` from this `FlowState`, utilised by `@promote`.
    '''
    return self.url

  @classmethod
  def from_str(cls, url_s: str):
    ''' Promote a `str` URL to a `FlowState`.
    '''
    return cls(url=URL(url_s))

  @classmethod
  @promote
  def from_URL(cls, url: URL):
    ''' Promote a `URL` URL to a `FlowState`.
    '''
    return cls(url=url)

  @classmethod
  def from_Flow(cls, flow: Flow):
    ''' Promote a `Flow` to a `FlowState`.
    '''
    return cls(
        url=flow.request.url,
        flow=flow,
        request=flow.request,
        response=flow.response,
    )

  @uses_pilfer
  def content_ready(self, P: "Pilfer"):
    ''' Block until this `FlowState`'s iterable content is ready.
    '''
    with P:
      self.iterable_content  # ensure the content has been made available

  @classmethod
  @uses_pilfer
  @uses_runstate
  def iterable_flowstates(
      cls,
      flowstates: Iterable,
      P: "Pilfer",
      runstate: RunState,
      **later_map_kw,
  ):
    ''' A generator yielding `FlowState` instances with a ready
        `.iterable_content` attribute, promoted from `flowstates`.

        This prepares the `FlowState`s concurrently, performing a
        `GET` if necessary, yielding them in the supplied order.

        Parameters:
        * `flowstates`: an iterable, notionally of `FlowState`s but
          actually any object which can be promoted to a `FlowState`
          such as a URL
        * `P`: optional `Pilfer` if not the ambient one
        * `runstate`: optional `RunState` if not the ambient one
        Other keyword arguments are passed to `Later.map` to control
        how things are fulfilled.

        Example:

            # call self.grok_the_page on several page URLs
            pages = [ f'url-of-page-n' for n in range(1,count) ]
            for flowstate in FlowState.iterable_flowstates(*pages):
                # we know this page can be parsed immediately
                info = self.grok_the_page(flowstate)
                ... apply info ...
    '''
    with P:
      for flowstate in pmap(
          lambda fs: (fs.content_ready(), fs)[-1],
          flowstates,
          concurrent=True,
          **later_map_kw,
      ):
        yield flowstate
        runstate.raiseif()

  def clear(self, *attrs):
    ''' Delete the named attributes `attrs`.
        We do this to clear derived attributes when we set an
        antecedant attribute.
    '''
    assert len(attrs) > 0
    for attr in attrs:
      try:
        delattr(self, attr)
      except AttributeError:
        pass

  @cached_property
  @fmtdoc
  def bs4parser(self):
    ''' The beautifulSoup parser name.
        The default comes from `{BS4_PARSER_DEFAULT==}`.
    '''
    # TODO: envvar? Pilfer config setting?
    return BS4_PARSER_DEFAULT

  @cached_property
  def url(self) -> URL:
    ''' The URL, obtained from `self.response.url` if missing.
    '''
    return URL(self.response.url)

  def urlto(self, other: URL | str) -> URL:
    ''' Retrn the `other` URL resolved against our own URL.
    '''
    return self.url.urlto(other)

  @cached_property
  def content_type(self) -> str:
    ''' The base `Content-Type`, eg `'text/html'`.
    '''
    ct = content_type(self.response.headers)
    if ct is None:
      return ''
    return ct.content_type

  @cached_property
  def content_type_params(self) -> Mapping[str, str]:
    ''' The parameters from the `Content-Type` as a mapping of the
        parameter's lowercase form to its value.
    '''
    params = {}
    for param_s in self.response.headers.get('content-type',
                                             '').split(';')[1:]:
      k, v = param_s.split('=', 1)
      params[k.strip().lower()] = v
    return params

  @property
  def content_charset(self) -> str | None:
    ''' The supplied `Content-Type` character set if specified, or `None`.
    '''
    return self.content_type_params.get('charset')

  @property
  def content_encoding(self) -> str:
    ''' The `Content-Encoding` response header, or `''`.
    '''
    return self.response.headers.get('content-encoding', '')

  @content_encoding.setter
  def content_encoding(self, new_encoding: str):
    ''' Set the `Content-Encoding` response header.
    '''
    self.response.headers['Content-Encoding'] = new_encoding or 'identity'

  @content_encoding.deleter
  def content_encoding(self):
    ''' Delete the `Content-Encoding` response header.
    '''
    self.response.headers.pop('content-encoding', None)

  @property
  def content_encodings(self) -> list[str]:
    ''' A list of the transforming encodings named in the `Content-Encoding` response header.
          The encoding `'identity'` is discarded.
      '''
    return [
        enc for enc in content_encodings(self.response.headers)
        if enc != 'identity'
    ]

  def _new_content(self):
    ''' Clear various properties derived from the content.
    '''
    self.clear(
        'iterable_content',
        'json',
        'links',
        'meta',
        'opengraph_tags',
        'soup',
        'text',
    )

  @uses_pilfer
  @promote(params=('url',))
  def METHOD(
      self,
      url: URL = None,
      *,
      P: "Pilfer",
      **rq_kw,
  ) -> requests.Response:
    ''' Do a `Pilfer.{self.method}` of `self.url` and return the `requests.Response`.
        This also updates `self.request` and `self.response`, sets
        `self.iterable_content`, and clears `self.content` and
        `self.soup` (meaning they will be rederived on next access).
    '''
    if url is None:
      url = self.url
    else:
      self.url = url
    # TODO: is the response closed in a timely fashion?
    #       Until consumed it occupies a slot in the urllib3 connection pool.
    #       We try to close in in self.__del__.
    pilfer_method = getattr(P, self.method)
    rsp = self.response = pilfer_method(url, stream=True, **rq_kw)
    # forget any cached derived values
    self.request = rsp.request
    self.url = url
    self._new_content()
    # this should be the decoded content, eg ungzipped
    self.iterable_content = ReIterable(rsp.iter_content(chunk_size=None))
    return rsp

  @cached_property
  def request(self):
    ''' Cached request object, obtained via `self.GET()` if needed.
    '''
    self.METHOD()
    return self.request

  @cached_property
  def response(self):
    ''' Cached response object, obtained via `self.GET()` if needed.
    '''
    return self.METHOD()

  @cached_property
  def iterable_content(self) -> Iterable[bytes]:
    ''' An iterable of the _decoded_ content.

        After a `self.METHOD()` this will be a clone of the `requests.Response` stream,
        otherwise it will be `[self.content]`.
    '''
    # there is no .iterable_content yet, expect it from the flow.response.content
    # flow.response.content?
    try:
      flow = self.flow
    except AttributeError:
      # no mitmproxy.http.HTTPFlow, use requests
      # requests.Response.iter_content?
      iter_content = self.response.iter_content
      return ReIterable(iter_content(chunk_size=65536))
    # TODO: can we accomodate a mitmproxy flow whose content is streaming in?
    return [flow.response.content]

  @cached_property
  @typechecked
  def content(self) -> bytes:
    ''' The response content, concatenated as a single `bytes` instance
        from `self.iterable_content`.
    '''
    content = b''.join(self.iterable_content)
    self.set_content(content)  # to clear the derived attributes
    return content

  @typechecked
  def set_content(self, content: bytes):
    ''' Set `self.content` and forget the `text` and `soup` attributes.
    '''
    self._new_content()
    self.content = content

  @uses_runstate
  @uses_verbose
  def download(
      self,
      save_filename,
      *,
      format_filename=False,
      runstate: RunState,
      verbose: bool,
      **atfn_kw,
  ):
    ''' Download this `FlowState` to `save_filename`.
        Return the saved `save_filename`.

        The optional argument `format_filename` may be set to true
        to treat the `save_filename` as a format string to format using
        `self.format_as()`.
    '''
    filename0 = save_filename
    if format_filename:
      save_filename = self.format_as(save_filename)
    content = self.iterable_content
    runstate.raiseif()
    dl_length = self.url.content_length
    with pfx_call(atomic_filename, save_filename, **atfn_kw) as f:
      bss = content
      if verbose:
        bss = progressbar(
            content,
            label=save_filename,
            total=dl_length,
            units_scale=BINARY_BYTES_SCALE,
            itemlenfunc=len,
            report_print=vprint,
        )
      for chunk in bss:
        runstate.raiseif()
        offset = 0
        length = len(chunk)
        while offset < length:
          with Pfx("write %d bytes", length - offset):
            written = f.write(chunk[offset:])
            if written < 1:
              warning("fewer than 1 bytes written: %s", written)
            else:
              offset += written
              assert offset <= length
        assert offset == length
    return save_filename

  @classmethod
  def download_url(cls, url: URL, save_filename: str, **dl_kw):
    ''' A convenience class method to download `url` to `save_filename`.
    '''
    return cls(url=url).download(save_filename, **dl_kw)

  @uses_verbose
  def as_Image(self, *, verbose: bool):
    ''' Return a `PIL.Image.Image` instance from the content.
        Raises `NotImoplementedError` if `PIL` is not available.
    '''
    try:
      from PIL import Image
    except ImportError as e:
      # no Pillow, so no Image
      raise NotImplementedError('PIL.Image not available: {e}')
    ext = self.url.ext
    with NamedTemporaryFile(prefix=f'.{self.url.basename}-image-', suffix=ext,
                            mode='wb') as T:
      self.download(T.name, exists_ok=True, verbose=verbose)
      return Image.open(T.name)

  @cached_property
  def text(self) -> str:
    ''' The text content of the URL.
        Note that this assumes UTF-8 if there is no specified
        charset, and decodes with `errors="replace"`; this means
        it will always return text - it may be mojibake.
    '''
    # assume UTF-8 if not specified
    charset = self.content_charset or 'utf-8'
    text = self.content.decode(charset, errors='replace')
    self.url.text = text
    return text

  @cached_property
  def json(self):
    ''' A python object decoded from the response JSON payload, an
        alias for `self.response.json`.
    '''
    content = self.content
    return json.loads(content)

  @cached_property
  def soup(self):
    ''' A `BeautifulSoup` of `self.content` for `text/html`, otherwise `None`.
    '''
    if self.content_type == 'text/html':
      soup = BeautifulSoup(self.text, self.bs4parser)
      self.url.soup = soup
    elif self.content_type in ('text/xml', ATOM_CONTENT_TYPE,
                               RSS_CONTENT_TYPE):
      soup = BeautifulSoup(self.text, 'xml')
      self.url.soup = soup
    else:
      vvwarning(
          f'{self.__class__.__name__}.soup: unsupported content type {self.content_type=}'
      )
      soup = None
    return soup

  @cached_property
  def meta(self):
    ''' The meta information from this page's body head meta tags.
        Return an object with the following attriubutes:
        - `.http_equiv`: the `meta` tags with `http-equiv` attributes
        - `.properties`: the `meta` tags with `property` attributes
        - `.tags`: the `meta` tags with `name` attributes
    '''
    meta_tags = TagSet()
    meta_properties = TagSet()
    meta_http_equiv = TagSet()
    soup = self.soup
    if soup is not None:
      if soup.head is None:
        warning("no HEAD tag")
      else:
        for tag in soup.descendants:  # was .head
          if isinstance(tag, str):
            continue
          if tag.name != 'meta':
            continue
          tag_content = tag.get('content')
          if not tag_content:
            continue
          if tag_name := tag.get('name'):
            meta_tags[tag_name] = tag_content
          if prop_name := tag.get('property'):
            try:
              tag_content = datetime.fromisoformat(tag_content)
            except ValueError:
              try:
                tag_content = int(tag_content)
              except ValueError:
                pass
            current = meta_properties.get(prop_name)
            if current is None:
              meta_properties[prop_name] = tag_content
            elif isinstance(current, list):
              meta_properties[prop_name].append(tag_content)
            else:
              meta_properties[prop_name] = [current, tag_content]
          if http_equiv := tag.get('http-equiv'):
            meta_http_equiv[http_equiv] = tag['content']
    meta = NS(
        tags=meta_tags, properties=meta_properties, http_equiv=meta_http_equiv
    )
    return meta

  @cached_property
  def links(self) -> Mapping[str, list[str]]:
    ''' A `defaultdict(list)` mapping `link` `rel=` values a list of `link` tags.
    '''
    links_by_rel = defaultdict(list)
    soup = self.soup
    if soup is not None:
      for link in soup.find_all('link'):
        for rel in link.attrs.get('rel', ('',)):
          links_by_rel[rel].append(link)
    return links_by_rel

  @cached_property
  def opengraph(self) -> dict:
    ''' The open graph properties as a `dict`, with their leading
        `"og:"` prefix removed.
        See https://ogp.me/
    '''
    # I have seen these misplaced into the META tags,
    # so get those then overwrite from the properties.
    return {
        k.removeprefix("og:"): v
        for k, v in (*self.meta.tags.items(), *self.meta.properties.items())
        if k.startswith("og:")
    }

  @cached_property
  def opengraph_tags(self) -> dict:
    ''' The open graph properties as a dict of tag names.
        Each tag name has the form `'opengraph.`*prop*`'`
        for the OpenGraph property named `og:`*prop*.
        See https://ogp.me/
    '''
    return {f'opengraph.{k}': v for k, v in self.opengraph.items()}

  def format_kwargs(self):
    ''' Return a `dict` for use with `FormatableMixin.format_as()`.
    '''
    url = self.url
    kwargs = dict(
        basename=url.basename or 'index.html',
        cleanpath=url.cleanpath,
        cleanrpath=url.cleanrpath,
        dirname=url.dirname,
        domain=url.domain,
        ext=url.ext,
        hostname=url.hostname,
        netloc=url.netloc,
        path=url.path,
        rpath=url.rpath,
        scheme=url.scheme,
        short=url.short,
        url=url.url_s,
    )
    if 'response' in self.__dict__:
      hdrs = self.response.headers
      kwargs.update(content_length=content_length(hdrs))
    return kwargs


@decorator
def with_base_url(method):
  ''' Decorator for methods which may require a `base_url`
        parameter, for example as context for some soup to parse where
        relative URLs must be resolved.

        Example:

            @with_base_url
            def soup_abs_hrefs(self, soup, *, base_url:str):
                """ Yield absolute URLs from `soup`. """
                for a in soup.find_all('a'):
                    href = a.get("href", "")
                    if not href or href=="#":
                        continue
                    href_url = URL(href)
                    if not href_url.isabs():
                        href_url = href_url.resolve(base_url)
                    yield href_url
    '''

  def based_method(self, *method_a, base_url=None, **method_kw):
    if base_url is None:
      base_url = self.sitepage_url
    return method(self, *method_a, base_url=base_url, **method_kw)

  return based_method

class SiteMapPatternMatch(namedtuple(
    "SiteMapPatternMatch", "sitemap pattern_test pattern_arg match mapping")):
  ''' A pattern match result:
      * `sitemap`: the source `SiteMap` instance
      * `pattern_test`: the pattern test object
      * `pattern_arg`: the argument to the pattern
      * `match`: the match result object from the pattern test
        such as an `re.Match` instance
      * `mapping`: a mapping of named values gleaned during the match
  '''

  def format_arg(self, extra: Mapping | None = None) -> str:
    ''' Treat `self.pattern_arg` as a format string and format it
        using `self.mapping` and `extra`.
    '''
    return self.pattern_arg.format_map(ChainMap(self.mapping, extra or {}))

@dataclass
class SiteMap(Entities, Ambient, Promotable):
  ''' A base dataclass for site maps.

      A `SiteMap` data class embodies domain specific knowledge about a
      particular website or collection of websites.

      The first `SiteMap` subclass defined in a module is set as
      the default `SITEMAP_CLASS` module attribute.

      It subclasses `cs.tagset.Entities` and gets its `.tagsets`
      via `self.pilfer` if unspecified. Use as a `UsesTagSet`
      domain requires setting:
      - `TYPE_ZONE` to the entity zone
      - `EntityClass` to the base `Entity` entity class
      See `cs.tagset.Entities` for details.

      A `Pilfer` instance obtains its site maps from the `[sitemaps]`
      clause in the configuration file, see the `Pilfer.sitemaps`
      property for specifics.

      A pilferrc configuration example:

          [sitemaps]
          docs.python.org = docs:cs.app.pilfer.sitemap:DocSite
          docs.mitmproxy.org = docs
          *.readthedocs.io = docs

      This says that websites whose domain matches `docs.python.org`,
      `docs.mitmproxy.org` or the filename glob `*.readthedocs.io`
      are all associated with the `SiteMap` referred to as `docs`
      whose definition comes from the `DocSite` class from the module
      `cs.app.pilfer.sitemap`. The `DocSite` class will be a subclass
      of this `SiteMap` base class.

      `SiteMap`s have a few class attributes:
      * `TYPE_ZONE`: the `ZonedTypes.type_zone` value for entities
        associated with this class
      * `URL_KEY_PATTERNS`: this is a list of `(match,keyformat)`
        2-tuples specifying cache keys for caching URL contents; the
        `pilfer mitm ... cache` filter consults these to decide what
        URLs to cache.
        See the `SiteMap.url_key` method.
      * `PREFETCH_PATTERNS`: this is a list of `(match,keyformat)`
        2-tuples specifying prefetch URLs for a URL's contents; the
        `pilfer mitm ... prefetch` filter consults these to decide what
        URLs to queue for prefetching.
        See the `SiteMap.content_prefetch` method.
  '''

  name: str | None = None
  pilfer: object = None
  tagsets: BaseTagSets | None = None
  request_semaphore: Semaphore | None = None

  URL_SCHEME = 'https://'

  DEFAULT_CONCURRENCY = 3

  TagsetsClass = SQLTags

  URL_KEY_PATTERNS = ()

  @classmethod
  def __init_subclass__(cls, **kw):
    ''' Set the first `SiteMap` in a module as its default `SITEMAP_CLASS`.
    '''
    super().__init_subclass__(**kw)
    module_name = cls.__module__
    M = sys.modules[module_name]
    if (sitemap_class := getattr(M, 'SITEMAP_CLASS', None)) is None:
      M.SITEMAP_CLASS = cls
      print(f'{module_name=}: {M.SITEMAP_CLASS=}')

  @uses_pilfer
  def __post_init__(
      self,
      *,
      P: "Pilfer",
  ):
    ''' Initialise `.pilfer` if omitted`, and then `.tagsets` from `self.pilfer`.
    '''
    cls = self.__class__
    if self.name is None:
      self.name = self.TYPE_ZONE
    if self.pilfer is None:
      self.pilfer = P
    if self.request_semaphore is None:
      self.request_semaphore = Semaphore(self.DEFAULT_CONCURRENCY)
    elif isinstance(self.request_semaphore, int):
      self.request_semaphore = Semaphore(self.request_semaphore)
    # Register this `SiteMap` by its `TYPE_ZONE`.
    by_type_zone = cls.by_type_zone
    try:
      self.TYPE_ZONE
    except AttributeError:
      vprint(f'no .TYPE_ZONE for SiteMap instance {self}')
    else:
      try:
        other_map = by_type_zone[self.TYPE_ZONE]
      except KeyError:
        # not already taken
        pass
      else:
        warning(f'replacing {self.TYPE_ZONE=} -> {other_map} with {self}')
      by_type_zone[self.TYPE_ZONE] = self
    super().__init__(tagsets=self.pilfer.sqltags)

  @classmethod
  def zone_sitemap(cls, type_zone: str):
    ''' The `SiteMap` associated with `type_zone`.
        This is also available as `SiteMap[type_zone]`.
    '''
    return cls.by_type_zone[type_zone]

  @classmethod
  @uses_pilfer
  def from_str(
      cls,
      sitemap_name: str,
      *,
      P: "Pilfer",
  ) -> Self:
    ''' Return the `SiteMap` instance known as `sitemap_name` in the ambient `Pilfer` instance.
    '''
    for name, sitemap in P.sitemaps:
      if name == sitemap_name:
        return sitemap
    raise ValueError(
        f'{cls.__name__}.from_str({sitemap_name!r}): unknown sitemap name'
    )

  @classmethod
  def from_zone(cls, type_zone: str):
    return cls.zone_sitemap(type_zone)

  @classmethod
  def from_tuple(cls, ent_key: tuple):
    self = cls.default()
    ent_type, key = ent_key
    if isinstance(ent_type, str):
      if '.' in ent_type:
        raise ValueError(f'{ent_type=} should be a type subname, with no dots')
      return self[f'{cls.TYPE_ZONE}.{ent_type}.{key}']
    return self[ent_type, key]

  @classmethod
  def by_db_key(cls, db_key: str | tuple, *, site_zone=None) -> SiteEntity:
    ''' Return the `SiteEntity` for the database wide `key`.
        Raise `ValueError` for invalid `db_key`.
        Raise `KeyError` for an unknown `db_key`.
    '''
    if isinstance(db_key, tuple):
      zone, subname, key = db_key
    else:
      zone, subname, key = ZonedTypes.type_parts_of(db_key)
    try:
      sitemap = cls.by_type_zone[zone]
    except KeyError as e:
      raise KeyError(f'{db_key=}: no SiteMap registered for {zone=}') from e
    return sitemap[subname, key]

  @cached_property
  def SiteMapCommand(self):

    class SiteMapCommand(self.CommandClass):
      sitemap = self

      def run(self, **run_kw):
        run_kw.setdefault('sitemap', self.sitemap)
        return super().run(**run_kw)

    if not SiteMapCommand.__doc__:
      SiteMapCommand.__doc__ = f'Subcommand for working with the {self.name} SiteMap.'
    return SiteMapCommand

  def entities_for(self,
                   spec,
                   pattern_name: str | None = None) -> Iterable["SiteEntity"]:
    ''' Produce the `SiteEntity` instances for `spec`.

        `spec` may be:
        - a URL matched by `SiteMap.entities_for(url)` method
        - a *zone*`.`*subtype*`:`*field*`=`*value* search string
        - a *zone*`.`*subtype*`:`*value* search string on the default field
        - a *zone*`.`*subtype*`.`*key* string

        Examples:

            http://example.com/section/article.html
            tvdb.actor:fullname=Joe Bloggs
            tvdb.actor.1234

        URLs are passed to `sitemap.entities_for()` for each `SiteMap`
        registered for that URL in the `pilferrc`.

        `zone.subtype:field=value` searches are pass to
        `SiteMap[zone].entities_for()`.

        Plain `zone.subtype.name` is passed to `SiteMap.by_db_key()`.
    '''
    # URLs
    if isinstance(spec, URL) or '://' in spec:
      base_entity_class = getattr(self, 'EntityClass', SiteEntity)
      entities = []
      for ent_class in public_subclasses(base_entity_class):
        try:
          ent, _ = ent_class.from_URL(spec, self, pattern_name=pattern_name)
        except URLPatternMatchError as e:
          continue
        yield ent
      return
    # zone.subname.key
    try:
      zone, subname, key = ZonedTypes.type_parts_of(spec)
    except ValueError as e:
      pass
    else:
      ent = self.by_db_key((zone, subname, key))
      yield ent
      return
    # tvdb.actor:fullname="Job Bloggs"
    try:
      zone, subtype, field, value = ZonedTypes.parse_zone_search(spec)
    except ValueError:
      pass
    else:
      try:
        site_zone = self.TYPE_ZONE
      except AttributeError:
        pass
      else:
        if zone != site_zone:
          warning(f'search {zone=} does not match {self.TYPE_ZONE=}')
        else:
          name_prefix = f'{zone}.{subtype}.'
          for tag_name in field, f'{zone}.{field}':
            for ent in self.find(**{tag_name: value}):
              if not ent.name.startswith(name_prefix):
                print(f'skip {ent.name=}')
                continue
              print("FOUND", ent)
              yield ent
      return
    raise ValueError(f'unrecognised {spec=}')

  def entity_for(self,
                 spec,
                 *,
                 pattern_name: str | None = None) -> Optional[SiteEntity]:
    ''' Return the first entity from `self.entities_for(spec)` or `None`.
    '''
    return get0(self.entities_for(spec, pattern_name=pattern_name))

  @property
  def name__(self):
    ''' The `SiteMap.name` with slashes replaced by double underscores.
    '''
    return self.name.replace("/", "__")

  def urlto(self, suburl, domain=None, *, scheme='https'):
    ''' Return the full URL for `suburl`.
        This is based on `urllib.parse.urljoin`.
    '''
    return urljoin(
        f'{scheme or self.URL_SCHEME}://{domain or self.URL_DOMAIN}',
        suburl,
    )

  @cached_property
  def url_root(self) -> str:
    ''' The root URL for this site, derived from `self.URL_DOMAIN`.
        This includes the trailing slash, eg `https://example.com/`
    '''
    return self.urlto('')

  # TODO: some notion of staleness
  # TODO: use pmap and Refreshable.refresh
  @classmethod
  @uses_pilfer
  @typechecked
  def refreshed_entities(
      cls,
      entities: Iterable[SiteEntity],
      *,
      P: "Pilfer",
      force=False,
  ) -> Generator["SiteEntity"]:
    ''' A generator yielding updated `SiteEntity` instances
        from an iterable of `SiteEntity` instances.

        Note that the updated entities may not be yielded in the
        same order as `entities`, depending on delays in fetching
        their sitepages; in particular entities with missing
        `.sitepage_url` or `.grok_sitepage()` will appear ahead of
        entities requiring a fetch.

        Parameters:
        - `entities`: an iterable of `SiteEntity` instances to update
        - `force`: optional flag to force an update even if the
          entity does not appear stale

        This functions by considering each entity in `entities`;
        if an entity has a `.sitepage_url` attribute and if it stale
        or `force`, place it on a queue of entities to have their
        `sitepage` URL fetched and grokked. Other entities are
        passed through immediately.

        The entities with `sitepage` URLs have a `request.GET`
        dispatched, concurrently mediated via the ambient `Pilfer's`
        `Later` work queue, and are passed, with their `FlowState`,
        to the grokking worker as their requests become ready i.e.
        that the request response headers have been received.  The
        worker then called `entity.grok_sitepage(flowstate)` to
        parse the content.
    '''
    # Prepare queues for processing:
    #
    # entities -> process_entities -> ent_spQ -> process_entity_sitepages
    #                    |                              |
    #                    v                              |
    #                 ent_fsQ <-------------------------+
    #                    |
    #                    v
    #         call entity.grok_sitepage(flowstate)
    #                    |
    #                    v
    #             updated entities
    start_time = time.time()
    ent_spQ = IterableQueue()
    ent_sps = ReIterable(ent_spQ)
    ent_fsQ = IterableQueue()

    def process_entities():
      ''' Process the iterable of entities.
          Entities with a custom `.update_entity` method or with no
          `.sitepage_url` or which are not stale are put directly only
          `ent_fsQ` with `None` for the `flowstate`.  Other entities
          are put on `flowstateQ` to be fetched.
      '''
      try:
        for entity in entities:
          if not isinstance(entity, SiteEntity):
            warning("not a SiteEntity: %s", r(entity))
            continue
          # TODO: a better staleness criterion
          if not force and not entity.refresh_needed():
            # do not update
            ent_fsQ.put((entity, None))
            continue
          sitepage_url = entity.sitepage_url
          if sitepage_url is None:
            # no sitepage, do not update
            ent_fsQ.put((entity, None))
            continue
          ent_spQ.put((entity, sitepage_url))
      finally:
        # close the (entity,sitepage) processor
        ent_spQ.close()
        # send one of the 2 end markers for the (entity,flowstate) queue
        ent_fsQ.put((None, None))

    def process_entity_sitepages():
      ''' Process the queue of `(entity,sitepage)` pairs from `ent_spQ`
          and put `(entity,flowstate)` 2-tuples onto `ent_fsQ`
          as the flowstates become ready (HTTP response received,
          content available in streaming mode).
      '''
      try:
        for (entity, sitepage), flowstate in zip(
            ent_sps,
            FlowState.iterable_flowstates(
                (ent_sp[1] for ent_sp in ent_sps),
                unordered=False,
            ),
        ):
          ent_fsQ.put((entity, flowstate))
      finally:
        # send one of the 2 end markers
        ent_fsQ.put((None, None))

    # dispatch the workers
    process_entitiesT = Thread(target=with_(P, process_entities), daemon=True)
    process_entity_sitepagesT = Thread(
        target=with_(P, process_entity_sitepages), daemon=True
    )
    process_entitiesT.start()
    process_entity_sitepagesT.start()

    # Process the (entity,flowstate) queue.
    # Each 2-tuple received will be:
    # - (None,None): an end marker from one of the workers - we expect 2
    # - (entity,None): an entity whose sitepage is unknown or unobtainable
    # - (entity,flowstate): an entity and a ready flowstate whose content can be processed
    #
    # TODO: this also needs to be a worker running a Later.map()
    n_end_markers = 0
    for qitem in ent_fsQ:
      entity, update_from = qitem
      if entity is None:
        # should be a (None,None) end marker
        assert update_from is None
        n_end_markers += 1
        if n_end_markers == 2:
          break
        # we do not yield the marker
        continue
      if update_from is None:
        # no update action, do nothing
        pass
      else:
        try:
          scandata = entity.scan_sitepage(update_from)
        except Exception as e:
          warning("exception for update_from=%s: %s", r(update_from), s(e))
          raise  # debug
        else:
          scandata.apply(entity)
      yield entity

  @staticmethod
  @decorator(decorable=lambda f: callable(f) and not isinstance(f, type))
  @typechecked
  def on(method, *patterns, **tags_kw):
    r'''A decorator for handler methods which specifies conditions
        which must match for this handler to be called.
        This decorator may be applied multiple times
        if the handler method should match various flows.

        Its positional parameters indicate the conditions under
        which this method will be fired; all must be true.
        Each use of the decorator appends a `(conditions,tags_kw)`
        2-tuple to the method's `.on_conditions` attribute,
        where `conditions` is list storing the conjunction of conditions
        and `tags_kw` is any *tag*`=`*format*` supplied in
        the decorator keyword arguments.

        The positional parameters have the following meaning:
        - a string consisting entirely of uppercase letters;
          this matches an HTTP method name such as `GET` or `POST`
        - a string containing no slash character (`'/'`):
          a filename glob to match against the URL hostname
        - a string containing a slash:
          if the string contains a `'<'` character consider it a
          string for a `URLPattern.path_pattern`, otherwise consider
          it a regular expression. to apply against the URL path.
          If a regular expression containing a `'<'` is desired it
          should be inserted as a _regexp_ `\N{LESS-THAN SIGN}`
          escape (_not_ a Python string escape).
          A leading slash anchors a regexp against the start of the path
          otherwise it may match anywhere in the path.
        - a regular expression object to apply against the URL path
        - subclass of `SiteEntity`: use its `.match_url()` class method
        - a `URLPattern`: use its `.match()` method
        - a callable: a function accepting a `FlowState` and the
          current match `TagSet`;
          it may return `None` or `False` for no match,
          or `True` or a `Mapping[str,str]` for a match

        Note that to avoid confusing the decorator the first condition
        cannot be a callable (unless it's a class, such as a `SiteEntity` subclass.
        However, it's usually a domain glob anyway.

        The keyword parameters specify `Tag`s to set on the match `TagSet`
        if the conditions have matched. The parameter value may be:
        - a callable: a function accepting a `FlowState` and the
          current match `TagSet` which computes the tag value
        - otherwise it should be a string which will be formatted
          using `.format_map(match)`

        For example this decoration matches the URL hostname
        `docs.python.org` and the URL path
        `/3/library/`*module_name*`.html`.
        On a match the resulting match tags will contain:
        * `'module_name'`: from the regular expression
        * `'cache_key'`: from the `cache_key=` argument

            @on(
                'docs.python.org',
                r'/3/library/(?P<module_name>[^/]+).html$',
                cache_key='module/{module_name}',
            )
            def cache_key_pydoc(self, flowstate, match: TagSet) -> str:
                # here one might fill in match['cache_key']
                # aka match.cache_key
                ........

        You may notice that the cache key doesn't mention the
        hostname; the caching system qualifies cache keys with their
        `SiteMap` name and so the key here need only be unique
        within domains served with this `SiteMap`.
    '''
    conditions = []
    for pattern in patterns:
      with Pfx(f'pattern={r(pattern)}'):
        if isinstance(pattern, type) and issubclass(pattern, SiteEntity):

          def maketest(entity_class):
            test_name = f'{entity_class.__name__}.match_url(flowstate.url)'

            def test(flowstate, match):
              vprint(f'@on: {test_name}: {flowstate.url=}')
              m, _ = entity_class.match_url(flowstate.url)
              if m is not None:
                match.update(m)
              return m

            test.__name__ = test_name
            return test
        elif isinstance(pattern, type) and issubclass(pattern, URLPattern):

          def maketest(entity_class):
            test_name = f'{pattern}.match(flowstate.url)'

            def test(flowstate, match):
              vprint(f'@on: {test_name}')
              m = pattern.match(flowstate.url)
              if m is not None:
                _, m = m
                if m is not None:
                  match.update(m)
              return m

            test.__name__ = test_name
            return test
        elif isinstance(pattern, str):
          if pattern.isupper():
            # a method name
            def maketest(method_name):
              test_name = f'flowstate.method == {method_name=}'

              def test(flowstate, match):
                vprint(f'@on: {flowstate.method=} vs {method_name=}')
                return flowstate.method == method_name

              test.__name__ = test_name
              test.method_name = method_name  # for use in breakpoints
              return test

          elif '/' in pattern:
            # a path match
            def maketest(pattern_s):
              if '<' in pattern_s:
                # a URLPatthern.path_pattern
                pattern = URLPattern(pattern_s)
                test_name = str(pattern)

                def test(flowstate, match):
                  vprint(f'@on: {test_name}')
                  m = pattern.match(flowstate.url)
                  if m is not None:
                    _, m = m
                    if m is not None:
                      match.update(m)
                  return m
              else:
                # a regexp for the URL path
                regexp = pfx_call(re.compile, pattern_s)
                if pattern_s.startswith('/'):
                  # match at the start of the path
                  test_name = f'flowstate.url.path ~ ^{regexp}'

                  def test(flowstate, match):
                    vprint(f'@on: {flowstate.url.path=} ~ ^{regexp}')
                    m = pfx_call(regexp.match, flowstate.url.path)
                    if m is None:
                      return None
                    return m.groupdict()
                else:
                  test_name = f'flowstate.url.path ~ {regexp}'

                  def test(flowstate, match):
                    vprint(f'@on: {flowstate.url.path=} ~ {regexp}')
                    m = pfx_call(regexp.search, flowstate.url.path)
                    if m is None:
                      return None
                    return m.groupdict()

              test.__name__ = test_name
              return test
          else:
            # filename glob on the URL host
            def maketest(glob):

              def test(flowstate, match):
                vprint(f'@on: {flowstate.url.hostname=} ~ {glob=}')
                return pfx_call(fnmatch, flowstate.url.hostname, glob)

              test.__name__ = f'flowstate.url.hostname ~ {glob=}'
              test.glob = glob
              return test

        elif isinstance(pattern, re.Pattern):
          # a path match
          def maketest(regexp):
            test_name = f'flowstate.url.path ~ {regexp}'

            def test(flowstate, match):
              vprint(f'@on: {flowstate.url.path=} ~ {regexp}')
              m = pfx_call(regexp.search, flowstate.url.path)
              if m is None:
                return None
              return m.groupdict()

            test.__name__ = test_name
            return test

        elif callable(pattern):
          # it should be a callable accepting a FlowState and the match TagSet
          # TODO: can it be inspected?
          _: Callable[FlowState, TagSet] = pattern

          def maketest(condition_func):
            citation = funccite(condition_func)

            def test(flowstate, match):
              vprint(f'@on: {citation}(flowstate:{flowstate.url=})')
              return condition_func(flowstate)

            test.__name__ = f'{citation}(flowstate)'
            return test

        else:
          raise RuntimeError(f'unhanlded @on condition {pattern=}')
        condition = maketest(pattern)
        assert condition is not None
        assert callable(condition)
        conditions.append(condition)
        del condition
    try:
      cond_attr = method.on_conditions
    except AttributeError:
      cond_attr = method.on_conditions = []
    cond_attr.append((conditions, tags_kw))
    return method

  @pfx_method
  @uses_verbose
  @promote
  def on_matches(
      self,
      flowstate: FlowState,
      methodglob: str | None = None,
      *,
      verbose: bool,
      **match_kw,
  ) -> Iterable[tuple[Callable, TagSet]]:
    ''' A generator yielding `(method,match)` 2-tuples for methods matched
        by `flowstate` and `match_kw`, being the matching bound method
        and a `TagSet` of values obtained during the match test.

        Parameters:
        * `flowstate`: the `FlowState` on which to match
        * `methodglob`: an optional filename glob constraining the chosen method names
        * `match_kw`: the `on_match` keyword arguments which must match

        The matching methods are identified by consulting the
        conditions in the method's `.on_conditions` attribute, a
        list of conjunctions normally defined by applying the `@on`
        decorator to the method.
        A `(method,match)` 2-tuple is yielded for each matching conjunction.

        *Note*: this means the same methods may be yielded multiple
        times if different conjunctions match (eg multiple matching
        `@on` decorators); this is because each condition may provide
        different `match` match results.
    '''
    cls = self.__class__
    for method_name in dir(cls):
      if methodglob is not None and not fnmatch(method_name, methodglob):
        continue
      try:
        method = getattr(self, method_name)
      except AttributeError:
        continue
      try:
        conditions = method.on_conditions
      except AttributeError:
        # no conditions, skip
        continue
      # Prepare the final match result.
      # Start with the URL attributes.
      url = flowstate.url
      match = TagSet(
          {
              attr: getattr(url, attr)
              for attr in (
                  'basename',
                  'cleanpath',
                  'cleanrpath',
                  'dirname',
                  'domain',
                  'hostname',
                  'netloc',
                  'path',
                  'port',
                  'rpath',
                  'scheme',
              )
          }
      )
      # set various other things
      match.update(
          # url cleaned relative path
          _=url.cleanrpath,
          # hostname/cleanpath
          __=f'{url.hostname}/{url.cleanrpath}',
          # rq method eg GET
          method=flowstate.method,
      )
      # eg "tvdb" for thetvdb.com, for use with sqltags
      try:
        type_zone = cls.TYPE_ZONE
      except AttributeError:
        pass
      else:
        match["type_zone"] = type_zone
      for conjunction, tags_kw in conditions:
        with Pfx("match %r", conjunction):
          for condition in conjunction:
            cond_spec = getattr(condition, "__name__", str(condition))
            with Pfx("on_matches: test %r vs %s", method_name, cond_spec):
              try:
                test_result = pfx_call(condition, flowstate, match)
              except Exception as e:
                warning("exception in condition: %s", e)
                # TODO: just fail? print a traceback if we do this
                raise
              # test ran, examine result
              if test_result is None or test_result is False:
                # failure
                break
              # success
              if test_result is True:
                # success, no side effects
                pass
              else:
                # should be a mapping, update the match TagSet
                # typical example: the result is a re.Match.groupdict()
                for k, v in test_result.items():
                  vprint(f'    set match[{k=}] = {v=}')
                  match[k] = v
          else:
            vprint("ALL CONDITIONS OK")
            # no test failed, this is a match
            # update the match with any format strings from @on
            for name, fmt in tags_kw.items():
              if callable(fmt):
                match[name] = fmt(flowstate, match)
              else:
                match[name] = fmt.format_map(match)
            yield method, match

  @pfx_method
  @promote
  def scan_matches(
      self,
      flowstate: FlowState,
      flowattr: str | None = None,
      methodglob: str = 'scan_*',
      no_apply=False,
      **match_kw,
  ):
    ''' Run all the scan methods in this `SiteMap` for `flowstate.url`.
        This runs:
        - `entity.scan_sitepage()` if the URL matches a `SiteEntty` sitepage pattern
        - all the `SiteMap.scan+*` methods whose `.on_conditions` match
          `flowstate` and ``match_kw`, as matched by `SiteMap.on_matches`
          and apply the scan results (unless `no_apply` is true).
        The result of each scan, a `ScanData`, is applied to its relevant entities.

        Parameters:
        * `flowstate`: the `FlowState` on which to match
        * `flowattr`: an optional attribute name of the `flowstate`
        * `methodglob`: an optional filename glob constraining the
          chosen method names; the default is `"scan_*"`
        * `match_kw`: the `on_match` keyword arguments which must match
        * `no_apply`: do not apply the results of the matches and scans,
          default `False`

        Each method should return a `ScanData` instance containing
        the information scanned from the page and its associated
        entities.
    '''
    ent0 = self.entity_for(flowstate.url)
    if ent0 is not None:
      scandata = ent0.scan_sitepage(flowstate)
      if not no_apply:
        scandata.apply(ent0)
    for method, match in self.on_matches(flowstate, methodglob, **match_kw):
      with Pfx("call %s", method.__qualname__):
        try:
          scandata: ScanData = method(flowstate, match)
          if not no_apply:
            scandata.apply(
                # provie the entities whose sitepage patterns match the URL
                *(
                    ent for ent in scandata.keys()
                    if ent.matches_url(flowstate.url, sitemap=self)
                )
            )
          printt(
              ["scandata", flowstate.url],
              {
                  ent.name: data
                  for ent, data in scandata
              },
          )
        except Exception as e:
          warning("%s.%s: url=%s: %s", self, method.__name__, flowstate.url, e)
          raise

  @pfx_method
  @promote
  def run_matches(
      self,
      flowstate: FlowState,
      flowattr: str | None = None,
      methodglob: str | None = None,
      **match_kw,
  ) -> Iterable[tuple[Callable, TagSet, Any]]:
    ''' Run all the methods in this `SiteMap` whose `.on_conditions`
        match `flowstate` and ``match_kw`, as matched by `SiteMap.on_matches`.
        Yield `(method,match,result)` 3-tuples from each method called.

        Parameters:
        * `flowstate`: the `FlowState` on which to match
        * `flowattr`: an optional attribute name of the `flowstate`
        * `methodglob`: an optional filename glob constraining the chosen method names
        * `match_kw`: the `on_match` keyword arguments which must match

        Each `method` is called as `method(self,flowstate,match)`
        where `method` and `match` were yielded from
        `on_matches(flowstate,**match_kw)`.

        If `flowattr` is not `None`, `getattr(flowstate,flowattr)`
        is passed as an additional positional parameter and if the
        method result is not `None` then the result is set as an
        updated value on `flowstate`.
    '''
    ent = self.entity_for(flowstate.url)
    if ent is not None:
      ent.grok_sitepage(flowstate)
    else:
      vprint(f'{self}.run_matches: no entity for {flowstate.url}')
    for method, match in self.on_matches(flowstate, methodglob, **match_kw):
      with Pfx("call %s", method.__qualname__):
        try:
          if flowattr is None:
            result = method(flowstate, match)
          else:
            attrvalue = pfx_call(getattr, flowstate, flowattr)
            result = method(flowstate, match, attrvalue)
        except Exception as e:
          warning("%s.%s: url=%s: %s", self, method.__name__, flowstate.url, e)
          raise
        else:
          if flowattr is not None and result is not None:
            pfx_call(setattr, flowstate, flowattr, result)
          yield method, match, result

  @pfx_method
  @promote
  def grok(
      self,
      flowstate: FlowState,
      flowattr: str | None = None,
      **run_match_kw,
  ) -> Iterable[tuple[Callable, TagSet, Any]]:
    ''' A generator to grok the fullness of this `flowstate`, deriving information.
        Usually this involves consulting the URL contents.
        This is a shim for `SiteMap.run_matches` calling any matching
        methods named `grok_*`.
        Yield `(method,match,result)` 3-tuples from each method called.
        Usually the `result` is a `TagSet`.
    '''
    if not (200 <= flowstate.response.status_code < 300):
      warning(
          f'{flowstate.url.short} {flowstate.response.status_code=} != 2xx, not grokking'
      )
      return
    yield from self.run_matches(flowstate, flowattr, 'grok_*', **run_match_kw)

  def matches(
      self,
      url: URL,
      patterns: Iterable,  # [Tuple[URLMatcher|Tuple[str, str], Any]],
      extra: Mapping | None = None,
  ) -> Iterable[SiteMapPatternMatch]:
    ''' A generator to match `url` against `patterns`, an iterable
        of `(match_to,arg)` 2-tuples which yields
        a `SiteMapPatternMatch` for each pattern which matches `url`.

        Parameters:
        * `url`: a `URL` to match
        * `patterns`: the iterable of `(match_to,arg)` 2-tuples
        * `extra`: an optional mapping to be passed to the match function

        Each yielded match is a `SiteMapPatternMatch` instance
        with the following atttributes:
        * `sitemap`: `self`
        * `pattern_test`: the pattern's first component, used for the test
        * `pattern_arg`: the pattern's second component, used by the caller to produce some result
        * `match`: the match object returned from the match function
        * `mapping`: a mapping of values gleaned during the match

        This implementation expects all the patterns to be
        `(match_to,arg)` 2-tuples, where `match_to` is either
        `URLMatcher` instance or a `(domain_glob,path_re)` 2-tuple
        which can be promoted to a `URLMatcher`.
        The match function is the `URLMatcher`'s `.match` method.

        The match is a mapping returned from the match function.

        The mapping is a `dict` initialised as follows:
        1: with the following attributes of the `url`:
           `basename`, `cleanpath`, 'cleanrpath', `dirname`, `domain`,
           `hostname`, `netloc`, `path`, `port`, `scheme`.
        2: with `_=url.cleanrpath` and `__=hostname/cleanrpath`
        3: with the entries from `url.query_dict()`
        4: with the contents of the `match` mapping
        Later items overwrite earlier items where they conflict.
    '''
    for match_to, arg in patterns:
      matcher = URLMatcher.promote(match_to)
      if (match := matcher.match(url, extra=extra)) is not None:
        # start with the URL attributes
        mapping = {
            attr: getattr(url, attr)
            for attr in (
                'basename',
                'cleanpath',
                'cleanrpath',
                'dirname',
                'domain',
                'hostname',
                'netloc',
                'path',
                'port',
                'scheme',
            )
        }
        # set _ to the url.path, __ to histname/path
        mapping.update(
            _=url.cleanrpath,
            __=f'{url.hostname}/{url.cleanrpath}',
        )
        # overlay any URL query terms
        mapping.update(url.query_dict())
        # overlay any match results
        mapping.update(match)
        yield SiteMapPatternMatch(self, match_to, arg, match, mapping)

  def match(
      self,
      url: URL,
      patterns: Iterable,
      extra: Mapping | None = None,
  ) -> SiteMapPatternMatch | None:
    ''' Scan `patterns` for a match to `url`, returning the first
        match `SiteMapPatternMatch` from `self.matches()`
        or `None` if no match is found.
    '''
    for matched in self.matches(url, patterns, extra=extra):
      return matched
    return None

  @OBSOLETE('SiteMap.default_cache_key or cache_key_*')
  @promote
  def url_key(
      self,
      url: URL,
      extra: Mapping | None = None,
  ) -> str | None:
    ''' Return a string which is a persistent cache key for the
        supplied `url` within the context of this sitemap, or `None`
        for URLs which do not have a key i.e. should not be cached persistently.

        A site with semantic URLs might have keys like
        *entity_type*`/`*id*`/`*aspect* where the *aspect* was
        something like `html` or `icon` etc for different URLs
        associated with the same entity.

        This base implementation matches the patterns in `URL_KEY_PATTERNS`
        class attribute which is `()` for the base class.
    '''
    match = self.match(url, self.URL_KEY_PATTERNS, extra=extra)
    if not match:
      return None
    return match.format_arg(extra=extra)

  @uses_pilfer
  def content_prefetch(
      self,
      match: SiteMapPatternMatch,
      flow,
      content_bs: bs,
      *,
      P: "Pilfer",
  ):
    ''' The generic prefetch handler.

        This parses `content_bs` and queues URLs for prefetching
        based on the value of `match.pattern_arg`.

        The `match.pattern_arg` should be a list of strings (or a single string).
        The supported strings are:
        - `"hrefs"`: all the anchor `href` values
        - `"srcs"`: all the anchor `src` values
    '''
    rq = flow.request
    rsp = flow.response
    url = rq.url
    print("PREFETCH from", url)
    ct = content_type(rsp.headers)
    with Pfx("content_prefetch: %s: %s", ct.content_type, url):
      if ct is None:
        warning('no content-type')
        return
      # parse the content
      if ct.content_type == 'text/html':
        encoding = ct.params.get('charset') or 'utf8'
        soup = BeautifulSoup(content_bs, 'html.parser', from_encoding=encoding)
      # TODO: text/xml, for RSS etc
      else:
        soup = None
      url = URL(url, soup=soup)
      to_fetch = match.pattern_arg
      prefetcher = P.state.prefetcher
      # promote bare string to list
      if isinstance(to_fetch, str):
        to_fetch = [to_fetch]
      with P:
        for pre in to_fetch:
          with Pfx(pre):
            match pre:
              case 'hrefs' | 'srcs':
                print("PREFETCH", pre, "...")
                if soup is None:
                  warning("unoparsed")
                  return
                a_attr = pre[:-1]  # href or src
                for a in soup.find_all('a'):
                  ref = a.get(a_attr)
                  if not ref:
                    continue
                  absurl = url.urlto(ref)
                  print("PREFETCH, put", absurl)
                  prefetcher.put(
                      absurl, get_kw=dict(headers={'x-prefetch': 'no'})
                  )
              case _:
                warning("unhandled prefetch arg")

  def update_mapping_from_meta(
      self,
      te: str | tuple | Mapping[str, Any],
      flowstate: FlowState,
      **update_kw,
  ):
    ''' Update a mapping from `flowstate.meta`.
        Return the mapping.

        If `te` is a string or tuple, obtain the mapping from `self[te]`.

        This applies the following updates:
        - `meta`: `flowstate.meta.tags`
        - `properties`: `flowstate.meta.properties`
        - `opengraph.*`: from properties commencing with `og:`
        - *type*`.*`: from properties commencing with *type*`:`
          where *type* comes from the `og:type` property
    '''
    # promote a SiteMap index to a SiteEntity
    if isinstance(te, (str, tuple)):
      te = self[te]
    # stash the raw meta and properties
    te["meta"] = flowstate.meta.tags.as_dict()
    te["properties"] = flowstate.meta.properties.as_dict()
    og = flowstate.opengraph_tags
    te.update(**og)
    og_type = og.get('opengraph.type')
    if og_type:
      # if there's a type, add the type:* properties also
      type_prefix = f'{og_type}:'
      te.update(
          **{
              f'{og_type}.{cutprefix(k,type_prefix)}': v
              for k, v in te.properties.items()
              if k.startswith(type_prefix)
          }
      )
    # apply whatever update_kw were supplied
    te.update(**update_kw)
    return te

  @classmethod
  @OBSOLETE
  @promote
  def entity_key(cls, flowstate: FlowState, **match) -> str | None:
    ''' Given a URL or `FlowState`, return the name of its primary `TagSet`.
        Return `None` if there is none.
    '''
    return None

  @on
  @promote
  def patch_soup_toolbar(
      self,
      flowstate: FlowState,
      match: Mapping[str, Any] | None = None,
      soup=None,
  ):
    # a list of tags for the toolbar
    tags = []
    for link, link_tags in flowstate.links.items():
      for tag in link_tags:
        tag_content_type = tag.attrs.get('type')
        if tag_content_type == ATOM_CONTENT_TYPE:
          try:
            href = tag.attrs['href']
          except KeyError:
            warning("no href in %s", tag)
          else:
            widget = BS4Tag(name='a', attrs=dict(href=href))
            widget.string = "ATOM"
            tags.append(widget)
        if tag_content_type == RSS_CONTENT_TYPE:
          try:
            href = tag.attrs['href']
          except KeyError:
            warning("no href in %s", tag)
          else:
            widget = BS4Tag(name='a', attrs=dict(href=href))
            widget.string = "RSS"
            tags.append(widget)
    if tags:
      # place a toolbar above the body content
      body = soup.body
      toolbar = BS4Tag(name='div')
      toolbar.append("Toolbar: ")
      for i, widget in enumerate(tags):
        if i > 0:
          toolbar.append(", ")
        toolbar.append(widget)
      toolbar.append('.')
      body.insert(0, BS4Tag(name='br'))
      body.insert(0, toolbar)
    return soup

  def find(self, *criteria, **crit_kw):
    ''' Find `SiteEntity` instances matching criteria.
        Promote a `SiteEntity` subclass in `criteria` into a `name~`
        criterion.
    '''
    # convert a SiteEntity class into a name~ criterion
    criteria = [
        f'name~{self.TYPE_ZONE}.{criterion.TYPE_SUBNAME}.*'
        if isinstance(criterion, type) and issubclass(criterion, SiteEntity)
        else criterion for criterion in criteria
    ]
    return super().find(*criteria, **crit_kw)

def default_sitemap_class_for(obj) -> type[SiteMap] | None:
  ''' Return the default `SiteMap` class for `obj` or `None` if
      `obj`'s module has no `.SITEMAP_CLASS attribute.
      The default class is the `SITEMAP_CLASS` attribute of the module
      which defined `obj`.  (A `SiteMap` subclass sets this attrubute
      automatically if it is not already set, so objects in the same
      module as the sitemap class have a sensible default.)
  '''
  module_name = obj.__module__
  M = sys.modules[module_name]
  try:
    return M.SITEMAP_CLASS
  except AttributeError as e:
    warning(
        f'default_sitemap_for({obj=}): module {M=} has no .SITEMAP_CLASS: {e}'
    )
    return None

def default_sitemap_for(obj) -> SiteMap:
  ''' Return the default `SiteMap` instance for `obj`;
      The default class is the `SITEMAP_CLASS` attribute of the module
      which defined `obj`.  (A `SiteMap` subclass sets this attrubute
      automatically if it is not already set, so objects in the same
      module as the sitemap class have a sensible default.)
  '''
  sitemap_class = default_sitemap_class_for(obj)
  if sitemap_class is None:
    return None
  return sitemap_class.default()

@decorator
def uses_sitemap(func, sitemap_class: type[Ambient] | None = None):
  ''' Provide a `sitemap:SiteMap` parameter if not specified.

      The optional `sitemap_class` decorator parameter may be used
      to specify which sitemap class to use; the default is the
      `SITEMAP_CLASS` attribute of the module which defined `func`.
      (A `SiteMap` subclass sets this attrubute automatically if
      it's not already set, so functions in the same module as the
      sitemap class have a sensible default.)

      Example:

          from cs.app.pilfer.sitemap import SiteMap, uses_sitemap

          @uses_sitemap
          def report(something, *, sitemap:SiteMap):
              # sitemap will be a FooSiteMap if not specified by the caller

          class FooSiteMap(SiteMap):
              ....
  '''
  if sitemap_class is None:
    get_default_sitemap = partial(default_sitemap_for, func)
  else:
    get_default_sitemap = sitemap_class.default
  return default_params(func, sitemap=get_default_sitemap)

# expose the @on and @grok_entity_page decorators globally
on = SiteMap.on

class HasSiteMap:
  ''' A mixin providing a `.sitemap` cached property which derives
      a default `SiteMap` from the instance's class' module default
      `SiteMap` via `default_sitemap_for`.
  '''

  @cached_property
  def sitemap(self):
    ''' The default `.sitemap` is derived from the instance's class' module default `SiteMap`.
    '''
    return default_sitemap_for(self.__class__)

class SiteEntity(Entity, HasSiteMap, FeedEntryMixin, NoAttrs):
  ''' A base class for entities associated with a `SiteMap`.

      This provides the following additional facilities:

      If the entity class has a *FOO*`_FORMAT` attribute
      then `self.`*foo*` will return that formatted against the entity
      A common example is to provide a `SITEPAGE_URL_FORMAT` class
      attribute to enable a `.sitepage_url` attribute which returns the
      primary web page for the entity.

      Entity update: entities support individual update via the
      `Refreshable.refresh()` mixin method and bulk update via
      `SiteMap.refreshed_entities(Iterabe[SiteEntity])`.

      The following class attributes have special meaning:
      * *NAME*`_URL_PATTERN`:
        this is a `URLPattern` string to match URLs associated with
        this kind of entity

      The `SITEPAGE_URL_PATTERN` is a pattern for the canonical
      page for this entity and should contain enough information
      to `.refresh()` it.

      Atom/RSS feeds:
      The `SiteEntity` clas subclasses `FeedEntryMixin` so that any
      entity may be an entry in web feed; for subclasses which may
      also be feeds themselves, such as one for a television series,
      they must subclass `FeedMixin` _ahead_ of the `SiteEntity`
      superclass.
  '''

  # default staleness is 1 day
  REFRESH_LIFESPAN = 86400

  def __init_subclass__(cls, **kw):
    ''' `SiteEntity` subclass init - set `cls.url_re` from `cls.URL_RE` if present.
    '''
    super().__init_subclass__(**kw)
    sitemap_class = default_sitemap_class_for(cls)
    if sitemap_class is None:
      warning(
          f'{cls.__name__}: no default_sitemap_class_for(), not registering as its EntityClass'
      )
    else:
      # class __dict__ is a mappingproxy, and has no .setdefault() :-(
      if getattr(sitemap_class, 'EntityClass', None) is None:
        sitemap_class.EntityClass = cls
    # default TYPE_SUBNAME derived from the class name
    try:
      TYPE_SUBNAME = cls.__dict__['TYPE_SUBNAME']
    except KeyError:
      cls.TYPE_SUBNAME = cls.__name__.lower()
    try:
      type_zone = cls.TYPE_ZONE
    except AttributeError:
      host_fnmatch = None
    else:
      try:
        sitemap = SiteMap.default(type_zone)
      except KeyError:
        host_fnmatch = None
      else:
        try:
          host_fnmatch = sitemap.URL_DOMAIN
        except AttributeError as e:
          warning(f'{sitemap=}.URL_DOMAIN: {e}')
          breakpoint()
          raise
    for PATTERN, pattern_s in [(attr, pattern_s)
                               for (attr, pattern_s) in cls.__dict__.items()
                               if attr.endswith('_PATTERN')]:
      if isinstance(pattern_s, URLPattern):
        pattern = pattern_s
      else:
        pattern = URLPattern(pattern_s, host_fnmatch)
      setattr(cls, PATTERN.lower(), pattern)

  @property
  def name__(self):
    ''' The `SiteEntity.name` with slashes replaced by double underscores.
    '''
    return self.name.replace("/", "__")

  @cached_property
  def refresh_lock(self):
    return NRLock(self.name)

  @classmethod
  def default_class_sitemap(cls, zone=None) -> SiteMap:
    ''' The default `SiteMap` instance for this class based on `zone`.
        The default `zone` comes from `cls.TYPE_ZONE`.
        This is a wrapper for `SiteMap.default()`.
    '''
    raise RuntimeError(f'should use Entities.Default(cls.TYPE_ZONE)')
    if zone is None:
      zone = cls.TYPE_ZONE
    return SiteMap.default(zone=zone)

  @property
  def sitemap(self):
    ''' This property is the entity's `SiteMap`.
        If one has not been set, obtain it from the `SiteMap.default()` class method
        for `self.TYPE_ZONE` and record the result.
    '''
    # NB: not a cached property because we don't want to consume storage
    try:
      return self.__dict__['sitemap']
    except KeyError:
      sitemap = self.sitemap = SiteMap.default(self.TYPE_ZONE)
      return sitemap

  @sitemap.setter
  def sitemap(self, new_sitemap: "SiteMap"):
    self.__dict__['sitemap'] = new_sitemap

  @classmethod
  @pfx
  @promote
  def from_URL(
      cls,
      url: URL,
      sitemap: Optional["SiteMap"] = None,
      *,
      pattern_name=None,
  ) -> tuple[Self, dict]:
    ''' Return the `SiteEntity` from `sitemap` matching `url` and the match `dict`.
        Raises `URLPatternMatchError` (a subclass of `ValueError`)
        if the `url.path` does not match via
        `cls.match_url(,url,pattern_name=pattern_name)`.
    '''
    if sitemap is None:
      sitemap = Entities.default(cls.TYPE_ZONE)
    with Pfx("%s.from_URL(%s,%s)", cls.__name__, url, sitemap):
      match, match_name = cls.match_url(url, pattern_name=pattern_name)
      if match is None:
        raise URLPatternMatchError(
            f'no match from {cls.__name__}.match_url({url},{pattern_name=})'
        )
      try:
        type_key = match["type_key"]
      except KeyError as e:
        raise URLPatternMatchError(
            f'no type_key in match from {cls.__name__}.match_url({url},{pattern_name=}): {match=}'
        )
      ent = sitemap[cls, type_key]
      # annotate the entity with zone.sitepage_url or similar
      ent.setdefault(f'{ent.type_zone}.{match_name}_url', str(url))
      return ent, match

  @classmethod
  def type_key_from_href(cls, href: str, **from_URL_kw) -> str | None:
    ''' A convenience class method to return the `type_key` from
        an `href` URL for this type of entity, or `None` if it does
        not match.
    '''
    try:
      self, _ = cls.from_URL(href, **from_URL_kw)
    except URLPatternMatchError as e:
      ##warning(f'{cls.__name__}.type_key_from_href({href=}): {e}')
      return None
    return self.type_key

  @classmethod
  @uses_runstate
  def from_soup_hrefs(cls, soup, *, base_url: str,
                      runstate: RunState) -> set["SiteEntity"]:
    ''' Return a set of `SiteEntity` instances for anchor `href`s
        which match `cls`' sitepages.

        Example:

            @with_base_url
            def soup_articles(self, soup) -> set["Article"]:
              """ Return a set of `Article`s from some soup. """
              return Article.from_soup_hrefs(soup,base_url=base_url)
    '''
    ents = set()
    for a in soup.find_all('a'):
      runstate.raiseif()
      href = a.get("href", "")
      if not href or href == "#":
        continue
      ent_url = URL(href)
      if not ent_url.isabs():
        ent_url = ent_url.resolve(base_url)
      try:
        ent, _ = cls.from_URL(ent_url)
      except ValueError as e:
        # unrecognised, skip
        continue
      print("  ->", ent)
      if isinstance(ent, dict):
        print("***********************************\n\n\n")
        print(repr(ent), "-------------\n\nn\n")
        breakpoint()
      try:
        ents.add(ent)
      except TypeError as e:
        print("\n\nTYPERROR", e)
        print("***********************************\n\n\n")
        print(repr(ent), "-------------\n\nn\n")
        breakpoint()
        raise
    return ents

  def get(self, key, default=None):
    ''' The `Mapping.get` method, to ensure that it goes through `__getitem__`.
    '''
    try:
      return self[key]
    except KeyError:
      return default

  @classmethod
  def pattern(cls, pattern_name="sitepage_url") -> URLPattern | None:
    ''' Return a `URLPattern` for the specified page name, default `"sitepage_url"`.
    '''
    try:
      pattern_s = getattr(cls, f'{pattern_name.upper()}_PATTERN')
    except AttributeError as e:
      return None
    sitemap = SiteMap.default(cls.TYPE_ZONE)
    return URLPattern(pattern_s, sitemap.URL_DOMAIN)

  @classmethod
  def url_pattern_names(cls, *, sitemap: Optional['SiteMap'] = None):
    ''' The known URL pattern names, from a call to `cls.url_pattern_mapping()`.
    '''
    return cls.url_pattern_mapping(sitemap=sitemap).keys()

  @classmethod
  def url_pattern_mapping(
      cls,
      *,
      sitemap: Optional["SiteMap"] = None,
  ) -> dict[str, URLPattern]:
    ''' Return a mapping of `pattern_name`->`URLPattern` derived
        from the `*_URL_PATTERN` attributes of this class and its
        superclasses.
    '''
    if sitemap is None:
      sitemap = Entities.default(cls.TYPE_ZONE)
    pattern_map = {}
    for supercls in reversed(cls.__mro__):
      for clsattr, pattern_s in supercls.__dict__.items():
        if clsattr.endswith('_URL_PATTERN'):
          if pattern_s is None:  # a cleared pattern name
            if clsattr in pattern_map:
              del pattern_map[clsattr]
          else:
            pattern_map[clsattr] = pattern_s
    return {
        pattern_name:
        URLPattern(
            pattern_s, getattr(sitemap, 'URL_DOMAINS', sitemap.URL_DOMAIN)
        )
        for pattern_name, pattern_s in pattern_map.items()
    }

  @mapped_property
  def patterns(self, pattern_name: str) -> URLPattern:
    ''' A mapping of `pattern_name` to the `URLPattern`
        derived from `getattr(self,f'{pattern_name.upper()}_PATTERN')`.
    '''
    ptn = self.pattern(pattern_name)
    if ptn is None:
      raise KeyError(pattern_name)
    return ptn

  @mapped_property
  def url_paths(self, pattern_name) -> str:
    ''' A mapping of `pattern_name` to the URL path derived from
        that pattern via its `.url_path_for` method.
        derived from `getattr(self,f'{pattern_name.upper()}_PATTERN')`.
    '''
    ptn = self.patterns[pattern_name]
    return ptn.url_path_for(self)

  @mapped_property
  def urls(self, pattern_name) -> str:
    ''' A mapping of `pattern_name` to its pattern derived URL.
    '''
    url_s = self.url_paths[pattern_name]
    url_s = self.urlto(url_s)
    return url_s

  @classmethod
  @Trace
  @promote
  def match_url(
      cls,
      url: URL,
      *,
      pattern_name=None,
      sitemap: Optional["SiteMap"] = None,
      T: Trace,
  ) -> tuple[dict | None, str | None]:
    ''' Test whether `url` matches this `SiteEntity` subclass'
        pattern named `pattern_name` (default `"sitepage_url"`).
        Return `(None,None)` if there is no pattern for `pattern_name`.
        Otherwise return `(match,pattern_name)` where `match` is
        the result of `pattern.match(url)` and `pattern_name` is
        the name of the matchined pattern.
    '''
    T("url", url.short)
    try:
      pattern_mapping = cls.url_pattern_mapping(sitemap=sitemap)
    except Exception as e:
      warning(f'{cls=}.url_pattern_mapping(): {e}', exc_info=sys.exc_info())
      return None, None
    T('pattern_mapping', pattern_mapping)
    with Trace("pattern_mapping") as T2:
      for name, pattern in pattern_mapping.items():
        T2(f'{name=}:{pattern.short}')
        if pattern_name is not None and name != pattern_name:
          T2("skip, name != pattern_name")
          continue
        if pattern is None:
          T2("skip, erased pattern")
          continue  # an erased pattern
        T2(f'try {type(pattern).__name__}.match')
        try:
          match = pattern.match(url)
        except Exception as e:
          T2("match fails", e)
          warning(f'{pattern=}.match({url=}): {e}', exc_info=sys.exc_info())
          continue
        if match is not None:
          match_name = name.lower().removesuffix('_pattern'
                                                 ).removesuffix('_url')
          T2("match {match_name=}", match)
          return match, match_name
        T2("no match")
    T("no matches")
    return None, None

  @classmethod
  def matches_url(cls, url, **match_url_kw) -> bool:
    ''' Test whether `url` matches, a Boolean wrapper for `match_url()`.
    '''
    return cls.match_url(url, **match_url_kw)[0] is not None

  def __getattr__(self, attr):
    ''' A `SiteEntity` supports various automatic attributes.

        Formatted templates:
        If a lowercase attribute has a corresponding class attribute
        `{attr.upper()}_FORMAT` then `self.format_as()` is called
        with the format string to obtain the value.
        If `attr` ends with `_url` and the format result starts with a slash
        it is promoted to a URL by prepending the sitemap URL base
        (via `self.urlto()`).
        Example: `.sitepage_url` can be derived from `.SITEPAGE_URL_FORMAT`
        and the format string need only specify the path after the domain.

        Opengraph fallback:
        If `Entity.__getattr__(attr)` raises `AttributeError` and
        the tag `opengraph.{attr}` exists, return that.
    '''
    # first the usual entity stuff
    # which includes things like *_url because we define a .suffix_url method
    try:
      return super().__getattr__(attr)
    except AttributeError as e:
      cls = self.__class__
      # lower_case_name -> UPPER_CASE_NAME_PATTERN ?
      if attr.replace('_', '').islower():
        # *_PATTERN derived attributes
        ptnattr_name = f'{attr.upper()}_PATTERN'
        try:
          pattern_s = getattr(cls, ptnattr_name)
        except AttributeError:
          pass
        else:
          pattern = self.patterns[attr]
          url_s = pattern.url_path_for(self)
          # resolve *_url attributes
          if attr.endswith('_url'):
            url_s = self.urlto(url_s)
          return url_s
      # *_FORMAT derived attributes
      # .fmtname returns self.format_as(cls.FMTNAME_FORMAT)
      fmtattr_name = f'{attr.upper()}_FORMAT'
      try:
        format_s = getattr(cls, fmtattr_name)
      except AttributeError:
        pass
      else:
        try:
          formatted = self.format_as(format_s)
        except FormatAsError as e:
          warning("%s.format_as %r: %s", self, format_s, e)
          raise AttributeError(
              f'format {cls.__name__}.{fmtattr_name} {format_s!r}: {e.key}'
          ) from e
        else:
          # for attributes ending in _url, such as .sitepage_url
          # if the result commences with a / we consider it a subpath
          # of the site domain
          if attr.endswith('_url'):
            formatted = self.urlto(formatted)
          breakpoint()
          return formatted
      # no superclass attribute, try the opengraph property
      # TODO: opengraph allows multiple tags or multiple instancesand also structured tags eg og:image:url
      if attr != 'opengraph':
        try:
          og = self.opengraph  ## opengraph
        except AttributeError:
          pass
        else:
          try:
            return og[attr]
          except KeyError:
            pass
      raise AttributeError(f'{self.__class__.__name__}.{attr}')

  @mapped_property
  def og(self):
    ''' A mapping of the opengraph tags.
    '''
    return self.opengraph

  @require(lambda attr: attr.endswith('_url'))
  def suffix_url(self, attr) -> str:
    ''' The handler for attribute names ending in `"_url"`.
        We know there's no ['*_url'] tag at this point.
        We first try `self.urls[attr]` to derive if from the entity `*_URL_PATTERN`s
        then fall back to the opengraph tags.
        `sitepage_url` comes from `og:url`.
        Other URLs such as `image_url` come from `og:image` and so forth.
        If the URL is not an absolute URL it is resolved using `self.urlto()`.
    '''
    try:
      url_s = self.urls[attr]
    except KeyError:
      print(f'no self.urls[{attr=}], trying .opengraph')
      try:
        og = self.opengraph
      except AttributeError:
        raise ValueError(f'no opengraph tags')
      urlname = attr.removesuffix('_url')
      if urlname == 'sitepage':
        ogname = 'url'
      else:
        if urlname == 'clean':
          print(f'{attr=} {urlname=}')
          breakpoint()
        ogname = urlname
      try:
        url_s = og[ogname]
      except KeyError as e:
        raise ValueError(f'no opengraph[{ogname=}] tag') from e
    url_s = self.urlto(url_s)
    return url_s

  @require(lambda attr: attr.endswith('_urls'))
  def suffix_urls(self, attr) -> Collection[tuple[int, str]]:
    ''' The handler for attribute names ending in `"_urls"`.
        This returns a collection of `(pagenum,url)` 2-tuples for
        a multipage base URL.

        For example, `.sitepage_urls` is a tuple of `(pagenum,url)` 2-tuples.

        If the entity has no `sitepage_pagenum_high` attribute,
        this tuple only contains `(1,self.sitepage_url`).

        However, if there is a `sitepage_pagenum_high` then a tuple
        of `(pagenum,url)` 2-tuples is returned counting from
        `.sitepage_pagenum_low` (which defaults to 1) through to
        `sitepage_pagenum_high`, computed by
        `self.page_url(self.sitepage_url,pagenum)`.

        `SiteEntty` subclasses must provide a suitable `.page_url` method.
    '''
    base = attr.removesuffix('_urls')
    base_url: str = getattr(self, f'{base}_url')
    pagenum_high = getattr(self, f'{base}_pagenum_high', None)
    if pagenum_high is None:
      # return a 1-tuple of just the basic page url
      return (1, base_url),
    pagenum_low = getattr(self, f'{base}_pagenum_low', 1)
    return tuple(
        (pagenum, self.page_url(base_url, pagenum))
        for pagenum in range(pagenum_low, pagenum_high + 1)
    )

  def refresh(self, *, map=pmap, **refresh_kw):
    ''' We refresh related items in parallel by default.
    '''
    return super().refresh(map=map, **refresh_kw)

  @property
  def refresh_resource(self):
    ''' The default refresh resource is `self.sitepage_url`, supporting `Refreshable`.
    '''
    try:
      return self._url
    except AttributeError:
      return self.sitepage_url

  def clean_url(self, url_s: str) -> str:
    ''' Sometimes bogus URLs get into the data from bad web page metadata (or bugs).
        This implements cleanup of such URLs if that's possible.
        This default implementation returns the URL unchanged.
    '''
    return url_s

  @pfx_method
  @uses_runstate
  @uses_verbose
  def _refresh(self, *, data=None, runstate: RunState, verbose: bool):
    ''' The default `_refresh` method runs
        `self.scan_sitepage(self.sitepage_url)` and applies the resulting
        `ScanData` instance to the relevant (detected/recognised) entities.

        The relevant per-entity-type scan should be provided by
        each subclass' `.scan_sitepage(FlowState)->ScanData` method.
    '''
    vprint("_REFRESH", self.name)
    if data is not None:
      self.type_zone_update(data)
      return True
    try:
      url = self._url
    except AttributeError:
      url = getattr(self, 'sitepage_url', None)
      if url is None:
        warning(
            f'{self.__class__.__name__}:{self.name}:_refresh: self.sitepage_url -> None'
        )
        return False
    if isinstance(url, URL):
      url = str(url)
    url = self.clean_url(url)
    url = self.urlto(url)
    vprint(f'{self} refresh from {url}')
    with run_task(
        ##f'{self.__class__.__name__}[{self.name}].scan_sitepage({URL(url).short})',
        f'{self.__class__.__name__}[{self.name}] SiteEntity._refresh',
        ## report_print=verbose,
        tick_deferred=True,
    ) as proxy:
      with self.sitemap.request_semaphore:
        with self.sitemap:
          if SiteMap.current() is None:
            warning(f'{SiteMap.current()=}')
            print(f'{self.sitemap=}')
            breakpoint()
          runstate.raiseif()
          with proxy.ticker():
            try:
              scandata = self.scan_sitepage(
                  url, scandata=ScanData(name=self.name)
              )
            except (KeyError, AttributeError, ValueError, NameError) as e:
              warning(f'self:{self.name}.scan_sitepage({url=}): {e}')
              raise
            except Exception as e:
              ##warning(f'OTHER EXCEPTION: {e}')
              ##breakpoint()
              raise
    scandata.apply()
    return True

  @pfx_method
  @pagemethod
  @uses_scandata
  def scan_sitepage(
      self, flowstate: FlowState, *, scandata: ScanData
  ) -> ScanData:
    ''' The default scan of a sitepage - this returns a nearly empty `ScanData`
        because a site's pages need an entity specific parse.
        Return `scandata` (because it may have been made by the call).

        This base implementation updates the `ScanData` data for `self` with:
        - `http.request`: a record of the request and response headers from the `flowstate`
        - `html.meta`: the `flowstate.meta` tags
        - `html.properties`: the `flowstate.meta.properties`
        - `opengraph`: the `flowstate.opengraph_tags`

        A subclass' `scan_sitepage` method should call this base
        method to get the initial `ScanData` and then further update
        it from the scan.
    '''
    data = scandata[self]
    data[self.rq.tag_name] = self.rq(
        "sitepage",
        flowstate=flowstate,
        no_save=True,
    )
    soup = flowstate.soup
    if soup is None:
      warning('no flowstate.soup')
      print(f'{flowstate.url=}')
      print(f'{flowstate.content_type=}')
      ##breakpoint()
      return scandata
    # <head><title>
    title = soup.head.title or soup.body.title
    if title:
      title = title.get_text().strip()
      if title:
        data['title'] = title
    else:
      print("NO soup.head.title?")
      breakpoint()
    data["html.links"] = {
        rel: [tag.attrs.get('href')
              for tag in tags]
        for rel, tags in flowstate.links.items()
    }
    try:
      sitepage_urls = data['html.links']['canonical']
    except KeyError:
      pass
    else:
      if len(sitepage_urls) != 1:
        warning(
            f"expected 1 canonical link: {data['html.links']['canonical']=}, keeping the last"
        )
      sitepage_url = sitepage_urls[-1]
      try:
        junk, real_url_suffix = sitepage_url.rsplit('|https://', 1)
      except ValueError:
        if not sitepage_url.startswith('https://'):
          warning(
              f'{self.name}: no HTTPS on canonical URL {sitepage_url=} ignoring'
          )
          sitepage_url = None
        pass
      else:
        warning(f'{self.name}: BOGUS canonical URL {sitepage_url=} adjusting')
        sitepage_url = f'https://{real_url_suffix}'
      if sitepage_url is not None:
        data['sitepage_url'] = sitepage_urls[0]
    data["html.meta"] = flowstate.meta.tags.as_dict()
    data["html.properties"] = flowstate.meta.properties.as_dict()
    data['opengraph'] = dict(flowstate.opengraph)
    # no canonical link in the html? look in the opengraph for og:url
    if 'sitepage_url' not in data and 'url' in data['opengraph']:
      data['sitepage_url'] = data['opengraph']['url']
    print(self.name, 'scan_soup')
    self.scan_soup(flowstate.soup, sitemap=self.sitemap, scandata=scandata)
    return scandata

  @uses_scandata
  def scan_soup(self, soup, sitemap, *, scandata: ScanData) -> ScanData:
    return scandata

  @promote
  def grok_sitepage(self, flowstate: FlowState, match=None):
    ''' Call `self.scan_sitepage()` and then apply it to `self`.
    '''
    raise RuntimeError
    scandata = self.scan_sitepage(flowstate)
    scandata.apply(self)

  def format_kwargs(self):
    ''' The format keyword mapping for a `SiteEntity`.

        This includes:
        - the `Entity.format_kwargs()`
        - the values for any names in `type(self.tags)` with an
          upper case leading letter such as `URL_DOMAIN`
    '''
    kwargs = super().format_kwargs()
    etags = {
        k: v
        for k, v in self.tags.__class__.__dict__.items()
        if k[:1].isupper()
    }
    return ChainMap(etags, kwargs) if etags else kwargs

  @property
  def sitemap(self):
    ''' The `SiteMap` is the `tags_db`.
    '''
    return self.tags_db

  @cached_property
  def url_root(self):
    ''' Proxy to `self.sitemap.url_root`.
    '''
    return self.sitemap.url_root

  def urlto(self, path):
    ''' Proxy to `self.sitemap.urlto()`.
    '''
    return self.sitemap.urlto(path)

  @attr(tag_name='http.request')
  def rq(
      self,
      page="sitepage",
      *,
      flowstate: FlowState | None = None,
      method=None,
      no_save=False,
      tag_name=None,
  ):
    ''' Return and possibly update the entry in `self['http.request']`
        for the last request for this entity.
        If `flowstate` is provided, update the record from the `flowstate`
        (unless `no_save` is true, default `False`).
    '''
    if method is None:
      if flowstate is None:
        method = 'GET'
      else:
        method = flowstate.method
    if tag_name is None:
      tag_name = self.rq.tag_name
    tags = self.tags
    needs_save = False
    _rq = tags.get(tag_name)
    if _rq is None:
      needs_save = True
      _rq = {}
    for_page = _rq.get(page)
    if for_page is None:
      needs_save = True
      for_page = _rq[page] = {}
    for_method = for_page.get(method)
    if for_method is None:
      needs_save = True
      for_method = for_page[method] = {}
    if flowstate is not None:
      needs_save = True
      for_method.update(
          url=flowstate.url.url_s,
          request={
              hdr.lower(): value
              for hdr, value in sorted(flowstate.request.headers.items())
              if hdr.lower() != 'authorization'
          },
          response={
              hdr.lower(): value
              for hdr, value in sorted(flowstate.response.headers.items())
          },
      )
    if needs_save and not no_save:
      tags[tag_name] = _rq
    return _rq

  def rq_timestamp(self, *, page="sitepage", method="GET"):
    ''' Return the cached HTTP Response `Date` field for `page` as a UNIX timestamp.
    '''
    http_date = self._request(
        page=page, method=method
    ).get("response", {}).get("date")
    if http_date:
      return datetime_from_http_date(http_date).timestamp()
    return 0

  def update_from_meta(self, flowstate: FlowState, **update_kw):
    ''' Update this entity from the `flowstate.meta`.
    '''
    self.sitemap.update_mapping_from_meta(self, flowstate, **update_kw)

  def equivalents(self):
    ''' Return a list of equivalent `SiteEntity` instances from other type zones,
        derived from the keys in `self['equivalents']`.
        Unhandled keys elicit a warning and are discarded.
    '''
    with Pfx("%s.equivalents", self):
      equiv_keys = self.get('equivalents', [])
      equivs = []
      for eqk in equiv_keys:
        with Pfx(eqk):
          try:
            equiv = SiteMap.by_db_key(eqk)
          except KeyError as e:
            warning("no SiteEntity for key: %s", e)
            continue
          equivs.append(equiv)
    return equivs

  @classmethod
  def by_db_key(cls, db_key: str):
    ''' Return the `SiteEntity` for the database wide `key`.
    '''
    return SiteMap.by_db_key(db_key)

  def update_timestamp(self, purpose, signature) -> float:
    ''' Update the UNIX time recorded for `purpose` based on
        `signature`. Return the old time if there was one
        and its signature equals `signature`.  Otherwise
        update the timestamp and record it and the new signature.
    '''
    tag_name = f'timestamp.{purpose}'
    try:
      last_sig = self[tag_name]
    except KeyError:
      # no previous timestamp
      pass
    else:
      when, old_signature = last_sig
      if old_signature == signature:
        # unchanged
        return when
    when = time.time()
    self[tag_name] = [when, signature]
    return when

  @staticmethod
  @decorator
  def paginated(grok_page):
    ''' A decorator for methods to process a URL (such as `grok_sitepage`)
        where the information is spread out across multiple numbered pages.

        Classes whose methods utilise this decorator must implement:
        - `soup_count_pages(soup)->int` to compute how many pages
          there are from the soup of the first page
        - `page_url(base_url:str,page_num:int)->str` to compute the
          URL of the page numbered `pagenum` from a base URL
        Typically these would be implemented on the base `SiteEntity` subclass.

        The method being decorated should look like:

            def method(self, flowstate:FlowState, *a, pagenum:int, **kw):

        and the wrapped method which results looks like:

            def method(self,flowstate:FlowState, *a, pagenum:int|Ellipsis=Ellipsis, **kw):

        If `pagenum` is an `int`, to process a single page, the inner
        method will be called directly.

        If `pagenum` is `...` (`Ellipsis`, the default), the number
        of pages will be be obtained from the `flowstate.soup` via
        the `self.soup_count_pages` method and each page will be
        processed in turn. The URL of each page is computed with the
        `self.page_url(base_url,pagenum)` method.

        Note: the underlying method should expect to be accruing information
        to the information already in `self`. If the information
        should be reset, that should happen conditionally when
        `pagenum==1` so that the subsequent pages do not undo the
        work of previous pages.

        Example:

            @paginated
            def grok_sitepage(self, flowstate:FlowState, method=None, *, pagenum:int):
                # process the flowstate, expecting to be called once for each page
    '''

    @uses_runstate
    @promote
    def grok_pages_wrapper(
        self,
        flowstate: FlowState,
        *grok_a,
        runstate: RunState,
        pagenum: int | type(Ellipsis) = ...,
        **grok_kw,
    ):
      if pagenum is ...:
        base_url = str(flowstate.url)
        page_count = self.soup_count_pages(flowstate.soup)
        grok_page(self, flowstate, *grok_a, pagenum=1, **grok_kw)
        runstate.raiseif()
        pagenums = range(2, page_count + 1)
        pagenum_flowstate = progressbar(
            zip(
                pagenums,
                FlowState.iterable_flowstates(
                    (self.page_url(base_url, n) for n in pagenums),
                    unordered=False,
                ),
            ),
            "pages",
            total=len(pagenums)
        )
        for pagenum, flowstate in pagenum_flowstate:
          runstate.raiseif()
          grok_page(self, flowstate, *grok_a, pagenum=pagenum, **grok_kw)
      else:
        grok_page(self, flowstate, *grok_a, pagenum=pagenum, **grok_kw)

    return grok_pages_wrapper

  def download(self, save_filename: str = None, **fsdl_kw) -> str:
    ''' Download this entity to `save_filename` (default from the
        `self.download_url` basename).
    '''
    url = URL(self.download_url)
    if save_filename is None:
      save_filename = url.basename or 'index.html'
    save_filename = FlowState.download_url(url, save_filename, **fsdl_kw)
    self['download_fspath'] = abspath(save_filename)
    self.add('downloaded')
    return save_filename

  @uses_pilfer
  def image(self, variant: str = 'image', *, P: "Pilfer"):
    ''' Return a Pillow `PIL.Image.Image`, or `None`.
        The variant indicates which attribute contains the image
        URL: `.{variant}_url`.
        Return `None` if that attribute is missing or empty, or if
        the PIL library is unavailable.
    '''
    try:
      image_url = getattr(self, f'{variant}_url')
    except AttributeError:
      return None
    if not image_url:
      return None
    try:
      return FlowState.from_URL(image_url).as_Image()
    except NotImplementedError as e:
      warning('FlowState.from_URL: {e}')
      return None

  ########################################################################
  # FeedCommonMixin methods
  def feed_title(self, refresh=False):
    ''' Return the feed title from `self.title` or `self.fullname` or `self.name`.
    '''
    if refresh:
      self.refresh()
    try:
      title = self.title
    except AttributeError:
      try:
        title = self.fullname
      except AttributeError:
        title = self.name
    return title

  ########################################################################
  # FeedEntryMixin methods

  def feed_authors(self, *, refresh=False) -> Sequence[FeedPerson]:
    ''' Return a list of `FeedPerson`s.

        This default implementation assumes that `self` looks like
        ` cs.tagset.Entity` and that `self.author_ents` produces
        an iterable of objects which look like `SiteEntity` instances,
        which have a `.fullname` attribute and which may have
        `.email` and `.sitepage_url` attributes.
    '''
    return [
        FeedPerson.from_SiteEntity(ent, refresh=refresh)
        for ent in self.author_ents
    ]

  def feed_author(self, *, refresh=False) -> FeedPerson | None:
    return get0(self.feed_authors(refresh=refresh))

  def feed_entry_signature(self, *, refresh=False, **refresh_kw):
    ''' A signature for this entty's content.
        This default implemnetation just returns the time of last refresh.
    '''
    if refresh:
      self.refresh(**refresh_kw)
    return dict(
        name=self.name,
        refresh_last_update=self.get('refresh_last_update', 0),
    )

  def feed_id(self):
    return self.name

  def feed_image_url(self):
    return self.get('opengraph.image', {}).get('image')

  def feed_last_build_timestamp(self, *, refresh=False, **refresh_kw) -> float:
    ''' Return an updated timestamp for this feed based on the signatures of its entries.
    '''
    entries = self.feed_entries()
    if entries is None:
      print("NO FEED ENTRIES", self.name)
      print(self.feed_entries)
      breakpoint()
    return self.update_timestamp(
        'feed_content',
        [
            entry.feed_entry_signature(refresh=refresh, **refresh_kw)
            for entry in entries
        ],
    )

  def feed_link(self):
    ''' The default link to the origin, from `self.sitepage_url`.
    '''
    return self.sitepage_url

  ##################################################################
  # BS4 methods.
  @staticmethod
  def bs4(tag_name, *contents, **attrs) -> BS4Tag:
    ''' Create a BS4 `Tag` instance.
    '''
    tag = BS4Tag(name=tag_name, attrs=attrs)
    tag.extend(contents)
    return tag

  def anchor(self, text=None) -> BS4Tag:
    ''' Return an HTML anchor to this entity as a BS4 `Tag`.
    '''
    if text is None:
      text = self.title
    href = self.sitepage_url
    href = self.urlto(href)
    return self.bs4('a', text, href=href)

  @property
  def summary_title(self):
    title = self.feed_title()
    try:
      sitepage_url = self.sitepage_url
    except AttributeError as e:
      warning(f'{self.name}: no .sitepage_url: {e}')
    else:
      title += "\n" + sitepage_url
    return title

  def tabulate_summary(self, *, recurse=False, file=None):
    ''' Print a summary of this `SteEntity`.
    '''
    if file is None:
      file = sys.stdout
    img_max_width = 48
    img_max_height = 16
    wrap_width = 70
    self.refresh()
    rel_ents1 = list(unrepeated(not_none(self.refresh_related1())))
    if recurse:
      rel_ents = list(unrepeated(self.refresh_related()))
    else:
      rel_ents = ()
    Refreshable.refresh_bulk(tuple(rel_ents1) + tuple(rel_ents), concurrent=4)
    table = [[self.name, self.summary_title]]
    rel_ents1 = list(unrepeated(not_none(self.refresh_related1())))
    if rel_ents1:
      table.append(
          tuple([subent.name, subent.summary_title] for subent in rel_ents1)
      )
    image = self.image() or ''
    description = self.feed_description() or ''
    if image or description:
      if image:
        image = SixelImageString(image).resized_within(
            img_max_width, img_max_height
        )
      description = textwrap.fill(description, wrap_width)
      table.append([image, description])
      if recurse:
        rel_ents = list(unrepeated(self.refresh_related()))
        if rel_ents:
          subtables = []
          for subent in rel_ents:
            subtables.append(
                tuple(subent.tabulate_summary(recurse=True, file=file))
            )
          table.extend(subtables)
    return table

  def printt_summary(self, *, recurse=False, file=None, **printt_kw):
    table = self.tabulate_summary(recurse=recurse, file=file, **printt_kw)
    printt(*table, file=file, **printt_kw)

paginated = SiteEntity.paginated

class SiteWidget(Widget, HasSiteMap):

  @uses_sitemap
  def __init__(self, tag: BS4Tag, sitemap: SiteMap):
    super().__init__(tag)
    self.sitemap = sitemap

class SiteEntityWidget(Widget, ABC):
  ''' A base class for classes representing known widgets on a site
      web page which are associatd with a `SiteEntity`.

      This subclasses `cs.bs4utils.Widget` and provides:
      - `.sitemap`: the `SiteMap` associated with the widget
      - `.entity`: a cached property being the primary `Entity` for this widget
      - `.check_tag(tag)`: check if a tag is actually intended for
        this widget class; the default method just returns `True`
      - `.find_all(soup)`: find all the tags representing this
        widget class; the default method uses `cls.TAG_NAME` and
        `cls.FIND_ALL_CRITERIA`, then further winnows matched tags
        using `.check_tag`

      Subclasses must implement:
      - `.entity_key()`: a methdod to compute the zone subkey of the
        entity associated with the widget
      - `.scan_soup()`: a method to obtain data from `self.tag` and return a `ScanData`
  '''

  @uses_sitemap
  def __init__(
      self,
      tag: BS4Tag,
      *,
      sitemap: "SiteMap",
      entity: SiteEntity | None = None,
  ):
    super().__init__(tag)
    self.sitemap = sitemap
    if entity is not None:
      self.entity = entity
      self.entity_key = entity.type_key

  # most site widgets are DIVs
  TAG_NAME = 'div'

  @cached_property
  def entity_key(self):
    ''' The `type_key` derived from `self.tag`.
    '''
    raise NotImplementedError

  @cached_property
  def entity(self):
    ''' The `SiteEntity` associated with this `SiteEntityWidget`.
    '''
    return self.sitemap[self.__class__.EntityClass, self.entity_key]

  @classmethod
  def check_tag(cls, tag: BS4Tag) -> bool:
    ''' Test whether this tag is in fact an instance of the widget.

        The default sweep by `find_all` uses `cls.TAG_NAME` and
        `cls.FIND_ALL_CRITERIA`, then further winnows matched tags
        using this method.
    '''
    return True

  @classmethod
  def find_all(cls, soup) -> list[BS4Tag]:
    ''' The default `SiteEntityWidget.find_all`, which Finds all the BS4
        tags in `soup` matching `cls.TAG_NAME` and
        `cls.FIND_ALL_CRITERIA` where `cls.check_tag(tag)` is true.
    '''
    return [
        tag for tag in soup.find_all(cls.TAG_NAME, **cls.FIND_ALL_CRITERIA)
        if cls.check_tag(tag)
    ]

  @classmethod
  def scan(cls, soup, sitemap: SiteMap | None = None) -> list[Self]:
    ''' Return a list of all `SiteEntityWidget`s of this type found in `soup`.
    '''
    return [cls(sitemap=sitemap, tag=tag) for tag in cls.find_all(soup)]

  @classmethod
  @uses_scandata
  def scan_all(
      cls,
      soup,
      *,
      scandata: ScanData,
      sitemap: SiteMap | None = None,
      update: dict | None = None,
  ) -> tuple[list[Self], ScanData]:
    ''' Scan `soup` for all instances of this `SiteEntityWidget` and run
        each widget's `scan_soup()` method, applying the results to
        `scandata`.
        If `update` is provided, prefill each widget's scandata from `update`.
        Return a `(widgets,scandata)` 2-tuple of the widgets found
        and the `scandata`, which may have been created by the call.
    '''
    if getattr(cls, 'EntityClass', None) is None:
      # typical widget use here expected widgets to be associated
      # with a primary `SiteEntity` though it's not inherently bad
      # to not have that
      warning(f'scan_all(soup,..,scandata) with no {cls=}.EntityClass')
    widgets = list(cls.scan(soup, sitemap=sitemap))
    for widget in progressbar(widgets, f'scan for {cls.__name__}'):
      if update:
        data = scandata[widget.entity]
        data.update(update)
      widget.scan_soup(scandata=scandata)
    return widgets, scandata

  @abstractmethod
  @uses_scandata
  def scan_soup(self, *, scandata: ScanData) -> ScanData:
    ''' Scan `self.tag` and update `scandata`, primarily about
        `self.entity` but usually also about any other related entity
        information.
        Return `scandata` (because it may have been created with the call).
    '''
    raise NotImplementedError

  def printt(self, label=None, **printt_kw):
    if label is None:
      label = f'{self.__class__.__name__}:{id(self)}'
    printt_soup(self.tag, **printt_kw)

class BaseSiteMapCommand(BaseCommand):

  @classmethod
  def __init_subclass__(cls, **kw):
    super().__init_subclass__(**kw)
    sitemap_class = default_sitemap_class_for(cls)
    # class __dict__ is a mappingproxy, and has no .setdefault() :-(
    if getattr(sitemap_class, 'CommandClass', None) is None:
      print(f'set {sitemap_class}.CommandClass = {cls=}')
      sitemap_class.CommandClass = cls

  def pop_entity(self, argv: list[str]) -> SiteEntity:
    sitemap = self.options.sitemap
    try:
      ent_spec = argv.pop(0)
    except IndexError:
      raise GetoptError('missing entity')
    ent_key = ent_spec.removeprefix(f'{sitemap.TYPE_ZONE}.')
    ent = sitemap[ent_key]
    return ent

  def cmd_ent(self, argv):
    ''' Usage: {cmd} entity
          Set entity and provide a REPL.
    '''
    options = self.options
    printt(f'{self}.cmd_ent:', options.as_dict())
    breakpoint()
    if not argv:
      raise GetoptError('missing entity')
    ent = self.pop_entity(argv)
    BaseCommand.repl(self, local=dict(ent=ent))

  @popopts(
      f=('force', 'Force refresh of entities even if not stale.'),
      l=('long_mode', 'Long Mode.'),
      r=('recurse', 'Recurse into related entities.'),
  )
  def cmd_ls(self, argv):
    ''' Usage: {cmd} subname [type [key...]]
          List entities for this SiteMap.
    '''
    options = self.options
    force = options.force
    long_mode = options.long_mode
    recurse = options.recurse
    runstate = options.runstate
    if not argv:
      # list subnames - entity types
      for subname in sorted(set(subname for subname, type_key in self.keys())):
        print(subname)
        if long_mode:
          printt(
              *(
                  [
                      entity.type_key,
                      entity.get('fullname') or entity.get('title', ''),
                  ] for entity in map(
                      lambda key: self[key],
                      sorted(self.keys(subname=subname))
                  )
              ),
              indent='  '
          )
      return 0
    subname = argv.pop(0)
    if argv:
      ok = True
      for type_key in argv:
        if '.' in type_key:
          warning("invalid dot in type_key %r", type_key)
          ok = False
      if not ok:
        raise GetoptError('invalid type keys')
      keys = [(subname, key) for key in argv]
    else:
      # list all entities of this type
      keys = sorted(self.keys(subname=subname))
      print("self.keys ->", *map(r, keys))
    Q = ListQueue((self[key] for key in keys), unique=lambda ent: ent.name)
    for ent in self.updated_entities(Q, force=force):
      runstate.raiseif()
      print(ent.name)
      if long_mode:
        printt(*sorted(ent.items()), indent='  ')
      if recurse:
        for (attr, subents) in ent.related():
          print(attr, '->', [subent.name for subent in subents])

  @popopts(
      f=('force', 'Force refresh of entities even if not stale.'),
      r=('recurse', 'Recursively refresh related entities.'),
  )
  def cmd_refresh(self, argv):
    ''' Usage: {cmd} entity...
          Refresh the specified entities by fetching and grokking their site pages.
    '''
    if not argv:
      raise GetoptError("missing entities")
    for ent_spec in argv:
      with Pfx("entity %r", ent_spec):
        ent_key = ent_spec.removeprefix(f'{self.TYPE_ZONE}.')
        ent = self[ent_key]
        ent.refresh(force=self.options.force, recurse=self.options.recurse)
        ent.printt()

  @popopts
  def cmd_scan(self, argv):
    ''' Usage: {cmd} URLs...
          Scan the suppplied URLs, update entities accordingly.
    '''
    if not argv:
      raise GetoptError('missing URLs')
    for url in argv:
      print("scan", url)
      self.scan_matches(url, no_apply=self.options.dry_run)

if __name__ == '__main__':
  from csp.sitemaps.amazon import AmazonMap
  url = 'https://www.amazon.com.au/What-Happened-London-Adams-prequel-ebook/dp/B0BR6WC9YZ/ref=sr_1_1?crid=341M1XH6UZ82Q&dib=eyJ2IjoiMSJ9.v7LxCE6Q2r77rjqhei5L62H5AvOyAjAcLUUjs4rSlikgfSXijsl76yrS8FNdLrHQBvQny7pqRmmlD8hQNA379fVxstyRocZ7MObLb44crndfLd_XvhxbZeIq988uPaGPzjKS9E3wft2WpKprALVxVolFnUlkFNanNvxropsubY70GYJfsdR3di5LvchfBn4XUM1MCkDEidW8k2uYhIIXWaykY0miali9sf-fKVpfXqVp820T2Oyhp-TsWqzf1jelDMhPFQRImiVrx55Wp0YO9z4QxHMQNcDCfTZt6NbImVs.NZAB_-uYYyaX_fmIJiSBX7oVFope4egsnjlwOGG3Cc4&dib_tag=se&keywords=what+happened+in+london&qid=1783896845&sprefix=what+happened+in+l%2Caps%2C874&sr=8-1'
  am = AmazonMap()
  breakpoint()
