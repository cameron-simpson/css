#!/usr/bin/env python3

import asyncio
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cached_property, partial
import logging
import os
from os.path import expanduser, isabs as isabspath, join as joinpath
from getopt import GetoptError
from pprint import pformat, pprint
import re
import sys
from tempfile import NamedTemporaryFile
from typing import Iterable, Literal
from uuid import uuid4

from bs4 import BeautifulSoup
from typeguard import typechecked

from cs.bs4utils import printt_soup, Table
from cs.cmdutils import BaseCommand, popopts
from cs.context import stackattrs
from cs.deco import promote, vv
from cs.feeds import ATOM_CONTENT_TYPE, RSS_CONTENT_TYPE, FeedMixin
from cs.later import Later
from cs.lex import (
    cutprefix,
    cutsuffix,
    get_identifier,
    is_identifier,
    skipwhite,
)
import cs.logutils
from cs.logutils import debug, error, warning
import cs.pfx
from cs.pfx import Pfx, pfx_call
from cs.printt import printt
from cs.psutils import run
from cs.py.modules import import_extra
from cs.trace import Trace
from cs.tty import ttysizepx
from cs.urlutils import URL

from . import (
    DEFAULT_JOBS,
    DEFAULT_FLAGS_CONJUNCTION,
    DEFAULT_MITM_LISTEN_HOST,
    DEFAULT_MITM_LISTEN_PORT,
    DISTINFO,
)
from .parse import get_delim_regexp
from .pilfer import Pilfer
from .pipelines import PipeLineSpec
from .sitemap import BS4_PARSER_DEFAULT, BaseSiteMapCommand, FlowState, SiteEntity, SiteMap

def main(argv=None):
  ''' Pilfer command line function.
  '''
  return PilferCommand(argv).run()

@typechecked
def urls(url, stdin=None, cmd=None) -> Iterable[str]:
  ''' Generator to yield input URLs.
  '''
  if stdin is None:
    stdin = sys.stdin
  if cmd is None:
    cmd = cs.pfx.cmd
  if url != '-':
    # literal URL supplied, deliver to pipeline
    yield url
  else:
    # read URLs from stdin
    try:
      do_prompt = stdin.isatty()
    except AttributeError:
      do_prompt = False
    if do_prompt:
      # interactively prompt for URLs, deliver to pipeline
      prompt = cmd + ".url> "
      while True:
        try:
          url = input(prompt)
        except EOFError:
          break
        else:
          yield url
    else:
      # read URLs from non-interactive stdin, deliver to pipeline
      lineno = 0
      for line in stdin:
        lineno += 1
        with Pfx("stdin:%d", lineno):
          if not line.endswith('\n'):
            raise ValueError("unexpected EOF - missing newline")
          url = line.strip()
          if not line or line.startswith('#'):
            debug("SKIP: %s", url)
            continue
          yield url

class PilferCommand(BaseCommand):

  @dataclass
  class Options(BaseCommand.Options):
    configpath: str = field(
        default_factory=lambda: os.environ.get('PILFERRC') or
        expanduser('~/.pilferrc')
    )
    jobs: int = DEFAULT_JOBS
    flagnames: tuple[str] = tuple(
        DEFAULT_FLAGS_CONJUNCTION.replace(',', ' ').split()
    )
    db_url: str | None = None
    dl_output_format: str = '{basename}'

    @property
    def configpaths(self):
      ''' A list of the config filesystem paths.
      '''
      return [fspath for fspath in self.configpath.split(':') if fspath]

    @cached_property
    def later(self) -> Later:
      ''' The `Later` instance derived from the options.
      '''
      return Later(self.jobs)

    @cached_property
    def pilfer(self) -> Pilfer:
      ''' The `Pilfer` instance derived from the options.
      '''
      return Pilfer(
          later=self.later,
          rcpaths=self.configpaths,
          sqltags=self.db_url,
          verify=not getattr(self, 'no_check_certificates', False),
      )

    COMMON_OPT_SPECS = dict(
        **BaseCommand.Options.COMMON_OPT_SPECS,
        c_=('configpath', 'Colon separated list of config paths.'),
        j_=(
            'jobs',
            ''' How many jobs (actions: URL fetches, minor computations)
                to run at a time. Default: {DEFAULT_JOBS}
            ''',
            int,
        ),
        F_=(
            'flagnames',
            'Flags which must be true for operation to continue.',
            lambda flags: flags.replace(',', ' ').split(),
        ),
        load_cookies='Load the browser cookie state into the Pilfer session.',
        no_check_certificates='Do not verify SSL certificates.',
        u='unbuffered',
        x=('trace', 'Trace action execution.'),
    )

  def run(self, **kw_options):
    with self.options.pilfer:
      return super().run(**kw_options)

  @contextmanager
  def run_context(self):
    ''' Apply the `options.runstate` to the main `Pilfer`.
    '''
    options = self.options
    badopts = False
    # sanity check the flagnames
    for raw_flagname in options.flagnames:
      with Pfx(raw_flagname):
        flagname = cutprefix(raw_flagname, '!')
        if not is_identifier(flagname):
          error('invalid flag specifier')
          badopts = True
    if badopts:
      raise GetoptError(f'invalid flags: {options.flagnames!r}')
    options.pilfer  # make the original Pilfer if not yet done
    with super().run_context() as options:
      with options.later:
        pilfer = options.pilfer
        with pilfer:
          with stackattrs(
              self.options,
              sqltags=pilfer.sqltags,
              # TODO: this feels clumsy
              db_url=pilfer.sqltags and pilfer.sqltags.db_url,
          ):
            if self.options.load_cookies:
              pilfer.load_browser_cookies(pilfer.session.cookies)
            pilfer.sitemaps_preload()
            yield options

  def popentity(self, argv: list[str], sitemap=None) -> SiteEntity:
    ''' Pop off the leading item of `argv` and return a `SiteEntity` bound to the entity it specifies.

        Recognised spcifications in order of test:
        - a string containing `://`: this is a URL which will be
          matches against the `*_URL_PATTERN` patterns of the
          `SiteEntity` classes
        - *zone*`.`*subtype*`:`*field*`=`*value: return `SiteEntity`
          insteances whose *field* is equal to *value*, or which
          contain *value* if the *field* is a list
        - entity name: the `SiteEntity` with this name
    '''
    if not argv:
      raise GetoptError('missing site-entity')
    entity_spec = argv.pop(0)
    with Trace(f'popentity {entity_spec=}') as T:
      try:
        ent = self.options.pilfer.entity_for(entity_spec)
      except ValueError as e:
        T("Pilfer.entity_for fails", e)
        T.printt()
        raise GetoptError(f'invalid {entity_spec=}')
      if ent is None:
        T("no match")
        T.printt()
        raise GetoptError(f'no match for {entity_spec=}')
    T("ent", str(ent))
    vv(T.printt)()
    return ent

  @staticmethod
  def get_argv_pipespec(argv, argv_offset=0):
    ''' Parse a pipeline specification from the argument list `argv`.
        Return `(PipeLineSpec,new_argv_offset)`.

        A pipeline specification is specified by a leading argument of the
        form *pipe_name*`:{`, followed by arguments defining functions for the
        pipeline, and a terminating argument of the form `}`.

        Note: this syntax works well with traditional Bourne shells.
        Zsh users can use 'setopt IGNORE_CLOSE_BRACES' to get
        sensible behaviour. Bash users may be out of luck.
    '''
    start_arg = argv[argv_offset]
    pipe_name = cutsuffix(start_arg, ':{')
    if pipe_name is start_arg or not pipe_name:
      raise ValueError('expected "pipe_name:{", got: %r' % (start_arg,))
    with Pfx(start_arg):
      argv_offset += 1
      spec_offset = argv_offset
      while argv[argv_offset] != '}':
        argv_offset += 1
      spec = PipeLineSpec(pipe_name, argv[spec_offset:argv_offset])
      argv_offset += 1
      return spec, argv_offset

  def cmd_atom(self, argv):
    ''' Usage: {cmd} entity|URL...
          Generate ATOM feeds for the specified entities (by name or URL).
          Shorthand for: feed -f atom
    '''
    return self.cmd_feed(['--format', 'atom'] + argv)

  @popopts(
      md=('show_md', 'Show metadata.'),
      modified=('Only update the cache if the content is modified.')
  )
  def cmd_cache(self, argv):
    ''' Usage: {cmd} URLs...
          Cache the GET content of URLs.
    '''
    if not argv:
      raise GetoptError('missing URs')
    options = self.options
    mode = 'modified' if options.modified else 'missing'
    show_md = options.show_md
    P = options.pilfer
    for url in argv:
      with Pfx("cache %s", url):
        md_map = P.cache_url(url, mode=mode)
        if show_md:
          print(url)
          for cache_key, md in sorted(md_map.items()):
            print(" ", cache_key)
            printt(
                *[
                    [f'    {mdk}', pformat(mdv)]
                    for mdk, mdv in sorted(md.items())
                ]
            )

  @popopts(md=('show_md', 'Show metadata.'))
  def cmd_cacheq(self, argv):
    ''' Usage: {cmd} [cache-keys...]
          Query the URLs associated with the cache keys.
    '''
    options = self.options
    show_md = options.show_md
    cache = options.pilfer.content_cache
    with cache:
      cache_keys = argv or sorted(cache.keys())
      if show_md:
        for cache_key in cache_keys:
          print(cache_key)
          md = cache.get(cache_key, {})
          printt(
              *([f'  {mdk}', pformat(mdv)] for mdk, mdv in sorted(md.items()))
          )
      else:
        printt(
            *(
                [cache_key, cache.get(cache_key, {}).get('url')]
                for cache_key in cache_keys
            )
        )

  def cmd_config(self, argv):
    ''' Usage: {cmd} [sitemap|domain {{sitecmd [args...] | [URL...]}}]
          List or query the site maps from the config.
          With no arguments, list the sitemaps.
          With a sitemap name (eg "docs") and no further arguments, list the sitemap.
          If a word follows the sitemap name, treat it as a subcommand of the sitemap.
          Otherwise assume all remaining arguments are URLs and print the the key for
          each URL.
    '''
    options = self.options
    P = options.pilfer
    if not argv:
      # list site maps
      if not P.sitemap_names:
        warning("no sitemaps defined in %s", ", ".join(P.rcpaths))
        return 0
      maps = defaultdict(list)
      for pattern, sitemap_name in P.sitemap_patterns:
        maps[sitemap_name].append(pattern)
      printt(
          *(
              [name, "\n".join(patterns)]
              for name, patterns in sorted(maps.items())
          )
      )
      return 0
    # use a particular sitemap
    map_name = argv.pop(0)
    sitemap = P.sitemap[map_name]
    if not argv:
      # no URLs: recite the site map patterns
      for pattern in sitemap.URL_KEY_PATTERNS:
        (domain_glob, path_re_s), format_s = pattern
        printt(
            ['Domain:', '*' if domain_glob is None else domain_glob],
            ['  Path RE:', path_re_s],
            ['  Format:', format_s],
        )
      return 0
    # a subcommand?
    argv0_ = argv[0].replace('-', '_')
    if is_identifier(argv0_):
      sitecmd = argv0_
      argv.pop(0)
      with Pfx(sitecmd):
        try:
          cmdmethod = getattr(sitemap, f'cmd_{sitecmd}')
        except AttributeError:
          cmds = sorted(
              name.removeprefix('cmd_')
              for name in dir(sitemap)
              if name.startswith('cmd_')
          )
          raise GetoptError(
              f'unknown sitemap command, expected one of {", ".join(cmds)}'
          )
        with stackattrs(
            sitemap,
            cmd=f'{options.cmd} {sitecmd}',
            options=self.options,
            subcmd=sitecmd,
        ):
          return cmdmethod(argv)
    # match URLs against the sitemap
    table = []
    for url in argv:
      with Pfx(url):
        U = URL(url)
        table.extend((
            ["URL:", url],
            ["  key:", sitemap.url_key(url)],
        ))
    printt(*table)

  @popopts
  def cmd_dbshell(self, argv):
    ''' Usage: {cmd}
          Open a dbshell on the Pilfer SQLTags.
    '''
    if argv:
      raise GetoptError(f'extra arguments: {argv=}')
    self.options.pilfer.dbshell()

  @popopts(
      o=(
          'dl_output_format', 'Output format string for the download filename.'
      )
  )
  def cmd_dl(self, argv):
    ''' Usage: {cmd} URLs...
          Download the specified URLs. "-" may be used to read URLs from stdin.
    '''
    if not argv:
      raise GetoptError(f'extra arguments: {argv!r}')
    options = self.options
    dl_output_format = options.dl_output_format
    runstate = options.runstate

    def dl(url_s):
      ''' The common logic for a download of a single URL.
      '''
      nonlocal dl_output_format, xit
      try:
        FlowState.download_url(url_s, dl_output_format, format_filename=True)
      except FileExistsError as e:
        warning("output path already exists: %s", e)
        xit = 1
      except OSError as e:
        warning("error saving: %s", e)
        xit = 1

    xit = 0
    for url_s in argv:
      runstate.raiseif()
      with Pfx("%r", url_s):
        if url_s == '-':
          for lineno, url_line in enumerate(sys.stdin, 1):
            url_s = url_line.rstrip('\n')
            with Pfx("stdin:%d: %r", lineno, url_s):
              runstate.raiseif()
              dl(url_s)
        else:
          if '://' in url_s:
            dl(url_s)
          else:
            try:
              ent = SiteMap.by_db_key(url_s)
            except KeyError as e:
              warning("cannot get entity %r: %s", url_s, e)
              xit = 1
              continue
            ent.printt()
            save_filename = ent.format_as(dl_output_format)
            print("  ->", save_filename)
            ent.download(save_filename)
    return xit

  @popopts(
      content=(
          'dump_content',
          ''' Dump the page content, normally omitted.
              Currently supports HTML (text/html) and JSON (application/json).
          ''',
      ),
      no_redirects='Do not follow redirects.',
  )
  def cmd_dump(self, argv):
    ''' Usage: {cmd} [METHOD] url [header:value...] [param=value...]
          Fetch url and dump information from it.
          The word "-" may be supplied instead of a URL to dump the
          stdandard input, parsing it as HTML.
    '''
    options = self.options
    P = options.pilfer
    if not argv and not sys.stdin.isatty():
      argv = ['-']
    if argv and argv[0] == '-':
      # "-" means dump the content of stdin
      url = argv.pop(0)
    else:
      # optional leading METHOD
      if argv and argv[0].isupper():
        method = argv.pop(0)
      else:
        method = 'GET'
      # url
      if not argv:
        raise GetoptError("missing URL")
      url = argv.pop(0)
      # optional header:value
      rqhdrs = {}
      while argv:
        name, offset = get_identifier(argv[0], extra='_-')
        if not name or not name.startswith(':'):
          # not a header
          break
        rqhdrs[name] = name[offset + 1:]
        argv.pop(0)
      # optional param=value
      params = {}
      while argv:
        name, offset = get_identifier(argv[0], extra='_-')
        if not name or not name.startswith('='):
          # not a parameter
          break
        params[name] = name[offset + 1:]
        argv.pop(0)
    if argv:
      raise GetoptError(f'extra arguments after URL/headers/params: {argv!r}')
    if url == '-':
      text = sys.stdin.read()
      soup = BeautifulSoup(text, BS4_PARSER_DEFAULT)
      printt_soup(soup)
      return 0
    printt(
        [method, url],
        tuple([name, value] for name, value in rqhdrs.items()),
        *([param, value] for param, value in params.items()),
    )
    # a normal URL: fetch it and dump
    rsp = P.request(
        url,
        method=method,
        headers=rqhdrs,
        params=(None if not params or method == 'POST' else params),
        data=(None if not params or method != 'POST' else params),
        allow_redirects=not options.no_redirects,
    )
    if rsp.status_code != 200:
      warning("%s %s -> status_code %r", method, url, rsp.status_code)
    flowstate = FlowState(
        url=url,
        request=rsp.request,
        response=rsp,
    )
    printt(
        [
            f'{flowstate.request.method} response {flowstate.response.status_code} headers:'
        ],
        *(
            [f'  {key}', value] for key, value in sorted(
                flowstate.response.headers.items(),
                key=lambda kv: kv[0].lower()
            )
        ),
    )
    soup = flowstate.soup
    if soup is None:
      if not flowstate.content_type.startswith('image/'):
        print("no soup for content_type", flowstate.content_type)
    else:
      table = []
      title = soup.head and soup.head.title
      if title:
        table.append(["Title:", title.string])
      meta = flowstate.meta
      if meta.tags:
        table.extend(
            (
                ['Tags:'],
                *(
                    [f'  {tag_name}', tag_value]
                    for tag_name, tag_value in sorted(meta.tags.items())
                ),
            )
        )
      if meta.properties:
        table.extend(
            (
                ['Properties:'],
                *(
                    [f'  {tag_name}', tag_value]
                    for tag_name, tag_value in sorted(meta.properties.items())
                ),
            )
        )
      links_by_rel = flowstate.links
      if links_by_rel:
        table.extend(
            (
                ["Links:"], *(
                    [
                        f'  {rel}',
                        "\n".join(
                            sorted(
                                f'{link.attrs["href"]} {link.attrs.get("type","")}'
                                for link in links
                                if link.attrs.get('href')
                            )
                        ),
                    ]
                    for rel, links in sorted(links_by_rel.items())
                )
            )
        )
      printt(*table)
    if self.options.dump_content:
      print("Content:", flowstate.content_type)
      if flowstate.content_type in (
          'text/html',
          'text/xml',
          ATOM_CONTENT_TYPE,
          RSS_CONTENT_TYPE,
      ):
        soup = flowstate.soup
        ##meta = flowstate.meta
        ##printt(meta)
        ##breakpoint()
        printt_soup(soup)
      elif flowstate.content_type in ('application/json',):
        jdata = flowstate.json
        if isinstance(jdata, dict):
          jkeys = list(jdata.keys())
          if len(jkeys) == 0:
            pprint(jdata)
          elif len(jkeys) > 1:
            printt(
                ['{'],
                *sorted(jdata.items()),
                ['}'],
            )
          else:
            jkey, = jkeys
            printt(
                [f'{{ {pformat(jkey)}'],
                *(
                    [f'    {pformat(k)}', v]
                    for k, v in sorted(jdata[jkey].items())
                ),
                ['}'],
            )
        else:
          pprint(jdata)
      elif flowstate.content_type.startswith('image/'):
        try:
          from PIL import Image
          from cs.imageutils import SixelImageString
        except ImportError as e:
          warning(f'missing PIL or cs.imageutils: {e}')
        else:
          with NamedTemporaryFile(
              suffix=f'.{flowstate.content_type.split("/",1)[-1]}',
              mode='wb') as T:
            for bs in flowstate.iterable_content:
              T.write(bs)
            T.flush()
            image = Image.open(T.name)
          print(
              f'{image.format} ({image.format_description}), {image.mode}, {image.size[0]}x{image.size[1]}'
          )
          exif = image.getexif()
          if exif:
            printt("EXIF:", exif)
          tsize = ttysizepx(sys.stdout)
          siximage = SixelImageString(image).resized_within(tsize.columns, 32)
          print(siximage)
      else:
        warning("No content dump for %s.", flowstate.content_type)

  @popopts(
      d_=('dirpath', 'Output directory for output_fspath, default ".".'),
      format_='Output format: atom (default) or rss.',
      limit=('Limit the number of entries in the feed, default 20.', int),
      o_=(
          'output_fspath',
          'Output the feed to the file output_fspath; "-" means the standard output.'
      ),
      refresh='Refresh the required web pages even if not stale.',
      reparse='Reparse the generated feed file as a sanity check.',
      sync='S3 sync to this endpoint.',
      url_prefix_='URL prefix for the endpoint.',
      uuid=(
          'Allocate a feed.uuid to the entity for Atom or RSS purposes,\n'
          'and use it in the default output filename.'
      ),
      xmlv='Provide a leading xml version tag.',
      y=('overwrite', 'Yes, overwrite of the feed file if it already exists.'),
  )
  def cmd_feed(self, argv):
    options = self.options
    format = options.format or 'atom'
    pilfer = options.pilfer
    if not argv:
      raise GetoptError('missing entity or URL')
    limit = options.limit or 20
    # TODO: treat the output_fspath as a format?
    if options.output_fspath and len(argv) > 1:
      raise GetoptError(
          'cannot specify the output path with more than 1 entity.'
      )
    xit = 0
    subpaths_by_ent = {}
    while argv:
      with Pfx(argv[0]):
        try:
          entity = self.popentity(argv)
        except GetoptError as e:
          warning(f'cannot recognise as an entity: {e}')
          xit = 1
          continue
        if not isinstance(entity, FeedMixin):
          warning(f'entity {entity} is not an instance of FeedMixin')
          xit = 1
          continue
        if options.uuid:
          try:
            feed_uuid = entity['feed.uuid']
          except KeyError:
            feed_uuid = entity['feed.uuid'] = uuid4()
        else:
          feed_uuid = None
        output_fspath = options.output_fspath
        if output_fspath != '-':
          if not output_fspath:
            output_fspath = (
                f'{feed_uuid}.{format}' if feed_uuid else
                f'{entity.sitemap.URL_DOMAIN}--{entity.name}.{format}'
            )
            subpaths_by_ent[entity] = output_fspath
          if not isabspath(output_fspath):
            output_fspath = joinpath(options.dirpath or ".", output_fspath)
        getattr(entity, f'{format}_save')(
            output_fspath,
            exists_ok=options.overwrite,
            refresh=options.refresh,
            xmlv=options.xmlv,
            limit=limit,
        )
        if output_fspath != '-':
          print(entity.name, output_fspath)
          if options.reparse:
            print("Reparse", output_fspath)
            rss_parser = import_extra('rss_parser', DISTINFO)
            with open(output_fspath) as rssf:
              parsed = rss_parser.parse(rssf.read())
            print("Language", parsed.channel.language)
            print("Atom", parsed.version)
            # Iteratively print feed items
            for item in parsed.channel.items:
              print(item.title)
              print(item.description[:50])
    if options.sync:
      aws_profile = os.environ['AWS_PROFILE']
      aws_endpoint = os.environ['PILFER_FEED_AWS_ENDPOINT']
      bucket = os.environ['PILFER_FEED_BUCKET']
      bucket_subdir = os.environ['PILFER_FEED_BUCKET_SUBDIR']
      bucket_url = os.environ['PILFER_FEED_BUCKET_URL']
      srcdir = options.dirpath
      dstdir = f's3://{bucket}/{bucket_subdir}'
      table = []
      for ent, subpath in sorted(subpaths_by_ent.items(),
                                 key=lambda ent_subpath: ent_subpath[0].name):
        table.extend(
            (
                [ent.name, output_fspath],
                (
                    [
                        getattr(
                            ent, 'title', getattr(ent, 'fullname', ent.name)
                        ),
                        f'{bucket_url}/{bucket_subdir}/{subpath}',
                    ],
                ),
            )
        )
      printt(*table)
      if True:
        run(
            [
                'rclone',
                'sync',
                srcdir,
                'cloudflare-cs-rss:rss/',
            ],
            doit=options.doit,
            quiet=options.quiet,
        )
      else:
        run(
            [
                'aws',
                's3',
                'sync',
                srcdir,
                dstdir,
                ('--profile', aws_profile),
                ('--endpoint', aws_endpoint),
            ],
            doit=options.doit,
            quiet=options.quiet,
        )
    return xit

  @popopts
  def cmd_from(self, argv):
    ''' Usage: {cmd} source [pipeline-defns...]
          Scrape information from source.
          Source may be a URL or "-" to read URLs from standard input.
    '''
    options = self.options
    P = options.pilfer
    if not argv:
      raise GetoptError("missing URL")
    url = argv.pop(0)
    # Load any named pipeline definitions on the command line.
    argv_offset = 0
    while argv and argv[argv_offset].endswith(':{'):
      spec, argv_offset = self.get_argv_pipespec(argv, argv_offset)
      P.pipe_specs[spec.name] = spec
    # prepare the main pipeline specification from the remaining argv
    if not argv:
      raise GetoptError("missing main pipeline")
    pipespec = PipeLineSpec(name="CLI", stage_specs=argv)
    # prepare an input containing URLs
    if url == '-':
      urls = (line.rstrip('\n') for line in sys.stdin)
    else:
      urls = [url]

    # sanity check the pipeline spec
    try:
      pipeline = pipespec.make_stage_funcs(P=P)
    except ValueError as e:
      raise GetoptError(
          f'invalid pipeline spec {pipespec.stage_specs}: {e}'
      ) from e

    async def print_from(item_Ps):
      ''' Consume `(result,Pilfer)` 2-tuples from the pipeline and print the results.
      '''
      async for result, _ in item_Ps:
        print(result)

    async def run():
      # consume everything from the main pipeline
      await print_from(pipespec.run_pipeline(urls))
      # close and join any running diversions
      async for diversion_name in P.close_diversions():
        print("CLOSED DIVERSION", diversion_name)

    asyncio.run(run())

  @popopts
  def pop_mitm_action(self, argv):
    ''' Pop a mitm action specification, return `(action,hook_names,criteria)`.
    '''
    from .mitm import MITMHookAction
    if not argv:
      raise GetoptError("missing mitm action")
    action_s = argv.pop(0)
    criteria = []
    with Pfx("%r", action_s):
      try:
        action, offset = MITMHookAction.parse(action_s)
        with Pfx(offset):
          # @hook,...
          if action_s.startswith('@', offset):
            offset += 1
            # TODO: gather commas separated identifiers
            end_hooks = action_s.find('~', offset)
            if end_hooks == -1:
              hook_names = action_s[offset:].split(',')
              offset = len(action_s)
            else:
              hook_names = action_s[offset:end_hooks].split(',')
              offset = end_hooks
          else:
            hook_names = []
        while offset < len(action_s):
          with Pfx(offset):
            # ~ /url-regexp/
            if action_s.startswith('~', offset):
              offset = skipwhite(action_s, offset + 1)
              regexp_s, offset = get_delim_regexp(action_s, offset)
              regexp = pfx_call(re.compile, regexp_s)
              criteria.append(lambda url_s: regexp.match(url_s))
            else:
              raise ValueError('unparsed text: {action_s[offset:]!r}')
      except ValueError as e:
        raise GetoptError("bad action: %s", e) from e
    return action, hook_names, criteria

  @popopts(
      proxy_=''' Upstream proxy to use, default from $https_proxy.
                 Supply an empty string to force no proxy.
             '''
  )
  def cmd_mitm(self, argv):
    ''' Usage: {cmd} [@[address]:port] action[(params...)][@hook,...][~/url-regexp/...]...
          Run a mitmproxy for traffic filtering.
          @[address]:port   Specify the listen address and port.
                            Default: {DEFAULT_MITM_LISTEN_HOST}:{DEFAULT_MITM_LISTEN_PORT}
          Actions take the form of an action name, optionally
          followed by :params to specify parameters to prepend to
          calls, optionally followed by @hook,... to specify which
          mitmproy hooks should call the action.
          The function for an action is called with 2 positional
          parameters, the hook name and the mitmproxy Flow instance.
          If additional parameters are specified they are prepaended
          to the positional and keyword arguments to the function.
          If hook names are not specified they are obtained from
          the action function's .default_hooks attribute.
          Predefined actions:
            cache   Cache URL content according to the pilfer sitemaps.
            dump    Dump request information according to the pilfer sitemaps.
            print   Print the request URL.
          The action name can actually take 2 forms:
          - a identifier, which must be a predefined action name
          - a dotted name followed by a colon and another dotted subname,
            which specifies a callable object from an importable module
          Examples:
          - `cache`: the predefined "cache" action on its default hooks.
          - `dump@requestheaders`: the predefined "dump" action on
            the "requestheaders" hook.
          - `my.module:handler(3,x=4)@requestheaders`: call
            `handler(3,hook_name,flow,x=4)` from module `my.module`
            on the "requestheaders" hook.
          It is generally better to use named parameters in actions because
          it is easier to give them default values in the function.
    '''
    from .mitm import MITMAddon, run_proxy
    listen_host = DEFAULT_MITM_LISTEN_HOST
    listen_port = DEFAULT_MITM_LISTEN_PORT
    # leading optional @[host:]port
    if argv and argv[0].startswith('@'):
      ip_port = argv.pop(0)[1:]
      with Pfx("@[address]:port %r", ip_port):
        try:
          host, port = ip_port.rsplit(':', 1)
          if host:
            listen_host = host
          listen_port = int(port)
        except ValueError as e:
          raise GetoptError(f'invalid [address]:port: {e}') from e
    if not argv:
      raise GetoptError('missing actions')
    bad_actions = False
    # make a MITMAddon and attach the CLI hooks
    mitm_addon = MITMAddon(logging_handlers=list(logging.getLogger().handlers))
    while argv:
      # end the filter specifications
      if argv[0] == '-' or argv[0].startswith(('http://', 'https://')):
        break
      try:
        action, hook_names, criteria = self.pop_mitm_action(argv)
      except GetoptError as e:
        warning(str(e))
        bad_actions = True
      pfx_call(mitm_addon.add_action, action, hook_names, criteria or None)
    if bad_actions:
      raise GetoptError("invalid action specifications")
    if not argv:
      asyncio.run(
          run_proxy(
              listen_host,
              listen_port,
              addon=mitm_addon,
              upstream_proxy_url=self.options.proxy,
          )
      )
      return 0

    @promote
    def run_url(mitm_addon, flow: FlowState):
      flow.response  # for the side effect - does a GET
      pfx_call(mitm_addon.call_hooks_for, 'response', flow)

    for arg in argv:
      with Pfx("%r", arg):
        if arg == '-':
          if sys.stdin.isatty():
            while True:
              url_s = input(f'{self.options.cmd} URL> ')
              if url_s:
                run_url(mitm_addon, url_s)
          else:
            for url_s in sys.stdin:
              run_url(mitm_addon, url_s)
        else:
          url_s = arg
          run_url(mitm_addon, url_s)
    return 0

  def cmd_patch(self, argv):
    ''' Usage: {cmd} URL
          Patch the soup for URL and recite the result to the output.
    '''
    if not argv:
      raise GetoptError("missing URL")
    url = argv.pop(0)
    if argv:
      raise GetoptError(f'extra arguments: {argv!r}')
    flowstate = FlowState(url=url)
    # Patch the soup of a URL by calling all SiteMap.patch_soup_* methods.
    for method, match_tags, result in self.options.pilfer.run_matches(
        flowstate, 'soup', 'patch_soup_*'):
      print(method, match_tags)
    print(flowstate.soup)

  @popopts(
      l=('long', 'Do a full printt() instread of the shorter report style.'),
      r=('recurse', 'Recursively list the related subentities.'),
  )
  def cmd_print(self, argv):
    ''' Usage: {cmd} ent-spec...
          Print information about each ent-spec.
    '''
    if not argv:
      raise GetoptError('missing ent-specs')
    while argv:
      ent = self.popentity(argv)
      if self.options.long:
        ent.printt()
      else:
        ent.printt_summary(recurse=self.options.recurse)

  @popopts(
      f=('force', 'Force: refresh the entity even if it is not stale.'),
      r=('recurse', 'Recursively refresh the related subentities.'),
  )
  def cmd_refresh(self, argv):
    ''' Usage: {cmd} entity...
          Refresh the specified entities by fetching and grokking their site pages.
    '''
    if not argv:
      raise GetoptError("missing entities")
    while argv:
      ent = self.popentity(argv)
      ent.refresh(force=self.options.force, recurse=self.options.recurse)
      ent.printt()

  def cmd_rss(self, argv):
    ''' Usage: {cmd} entity|URL...
          Generate RSS feeds for the specified entities (by name or URL).
          Shorthand for: feed -f rss
    '''
    return self.cmd_feed(['--format', 'rss'] + argv)

  @popopts(p=('makedirs', 'Make required intermeditate directories.'))
  def cmd_save(self, argv):
    ''' Usage: {cmd} URL savepath
          Save URL to the file savepath.
    '''
    try:
      url_s, savepath = argv
    except ValueError as e:
      raise GetoptError(f'expected URL and savepath: {e}')
    url = URL(url_s)
    options = self.options
    rsp = options.pilfer.save(url, savepath, makedirs=options.makedirs)
    if options.verbose:
      printt(
          [f'GET {url.short} => {rsp.status_code}'],
          *([f'  {hdr}', value] for hdr, value in rsp.headers.items()),
      )

  @popopts(apply='Apply the scanned information.')
  def cmd_scan(self, argv):
    ''' Usage: {cmd} URL
          Call every matching @on scan_* method for sitemaps matching URL.
    '''
    if not argv:
      raise GetoptError("missing URL")
    url = URL(argv.pop(0))
    print(url)
    if argv:
      raise GetoptError(f'extra arguments after URL: {argv!r}')
    options = self.options
    P = options.pilfer
    flowstate = FlowState.from_URL(url)
    if not options.force and not (200 <= flowstate.response.status_code < 300):
      warning(
          f'{flowstate.url.short} {flowstate.response.status_code=} != 2xx, not scanning'
      )
      return 1
    table = []
    with Trace("scan sitemaps") as T:
      for sitemap in P.sitemaps_for_url_host(url):
        with Trace(f'matched {sitemap}') as T2:
          print(f'P.sitemaps_for_url_host({url=})\n  -> {sitemap}')
          print("    look for matched scan_* methods via @on")
          for method, match in sitemap.on_matches(flowstate, 'scan_*'):
            T2(f'matched method {method}', match)
            print(f'      {method=}')
            scandata = method(flowstate, match)
            scandata.printt(f'{method}({flowstate.url.short},{match=})')
            breakpoint()
          print("    look via entities_for ...")
          for ent in sitemap.entities_for(url):
            print(f'      matched {ent.name}')
            scandata = trace(ent.scan_sitepage)(flowstate)
            scandata.printt()
    breakpoint()
    return 0

  @cached_property
  def cmd_sitemap(self):
    ''' A `BaseCommand` subclass with methods for each sitemap.
    '''

    class PilferSiteMapCommand(BaseCommand):
      ''' Access the defined site maps' CLIs by name.
      '''

    P = self.options.pilfer
    for sitemap_name in P.sitemap_names:
      sitemap = P.sitemap[sitemap_name]
      method_name = f'{BaseCommand.SUBCOMMAND_METHOD_PREFIX}{sitemap.name}'
      setattr(PilferSiteMapCommand, method_name, sitemap.SiteMapCommand)
    return PilferSiteMapCommand

  def cmd_tables(self, argv):
    ''' Usage: {cmd} URL
          Scan URL for TABLE elements and print them out.
    '''
    P = self.options.pilfer
    url, = argv
    if url == '-':
      text = sys.stdin.read()
      soup = BeautifulSoup(text, BS4_PARSER_DEFAULT)
      printt_soup(soup)
      return 0
    rsp = P.GET(
        url,
        ##headers=rqhdrs,
        ##params=(None if not params or method == 'POST' else params),
        ##data=(None if not params or method != 'POST' else params),
        ##allow_redirects=not options.no_redirects,
    )
    if rsp.status_code != 200:
      warning("%s %s -> status_code %r", url, rsp.status_code)
    flowstate = FlowState(
        url=url,
        request=rsp.request,
        response=rsp,
    )
    for table in Table.scan(flowstate.soup):
      print()
      table.printt()

sys.exit(main(sys.argv))
