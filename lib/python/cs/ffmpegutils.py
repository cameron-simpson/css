#!/usr/bin/env python3
#
# Convenience facilities for using FFmpeg (ffmpeg.org).
# - Cameron Simpson <cs@cskk.id.au> 30oct2016
#

'''
Convenience facilities for using FFmpeg (ffmpeg.org),
with invocation via `ffmpeg-python`.
'''

from collections import defaultdict, namedtuple
from dataclasses import dataclass
from functools import cached_property
import json
import os
from os.path import (
    dirname,
    isfile as isfilepath,
)
import shlex
from subprocess import CompletedProcess
import sys
from typing import Any, Iterable, List, Mapping, Optional, Self, Tuple, Union

import ffmpeg
from icontract import require
from typeguard import typechecked

from cs.deco import default_params, fmtdoc
from cs.dockerutils import DockerRun
from cs.fstags import FSTags, uses_fstags
from cs.lex import cutprefix
from cs.logutils import warning
from cs.mappings import attrable
from cs.pfx import Pfx, pfx
from cs.psutils import pipefrom, prep_argv, print_argv, run
from cs.py.func import akw
from cs.tagset import TagSet

__version__ = '20260531-post'

DISTINFO = {
    'keywords': ["python3"],
    'classifiers': [
        "Programming Language :: Python",
        "Programming Language :: Python :: 3",
    ],
    'entry_points': {
        'console_scripts': {
            'ffmpeg-docker': 'cs.ffmpegutils:main_ffmpeg_docker',
        },
    },
    'install_requires': [
        'cs.dockerutils',
        'cs.fstags',
        'cs.lex',
        'cs.logutils',
        'cs.mappings',
        'cs.pfx',
        'cs.psutils',
        'cs.tagset',
        'ffmpeg-python',
        ##'git+https://github.com/kkroening/ffmpeg-python.git@master#egg=ffmpeg-python',
        'typeguard',
    ],
}

FFMPEG_EXE_DEFAULT = 'ffmpeg'
FFMPEG_EXE_ENVVAR = 'FFMPEG_EXE'

# executable and image for use with docker
FFMPEG_DOCKER_EXE_DEFAULT = '/usr/local/bin/ffmpeg'
FFMPEG_DOCKER_IMAGE_DEFAULT = 'docker.io/linuxserver/ffmpeg'
FFMPEG_DOCKER_IMAGE_ENVVAR = 'FFMPEG_DOCKER_IMAGE'

@fmtdoc
def ffmpeg_exe():
  ''' Return the default ffmpeg executable from `${FFMPEG_EXE_ENVVAR}` or `{FFMPEG_EXE_DEFAULT=}`.
  '''
  return os.environ.get(FFMPEG_EXE_ENVVAR, FFMPEG_EXE_DEFAULT)

def main_ffmpeg_docker(argv=None):
  ''' The `ffm[peg-docker` command line implementation.
  '''
  if argv is None:
    argv = sys.argv
  sys.exit(ffmpeg_docker(*sys.argv[1:]).returncode)

class MetaData(TagSet):
  ''' Object containing fields which may be supplied to ffmpeg's -metadata option.
  '''

  FIELDNAMES = {
      'mp4': [
          'album',
          'album_artist',
          'author',
          'comment',
          'composer',
          'copyright',
          'description',
          'episode_id',
          'disc',
          'genre',
          'grouping',
          'lyrics',
          'network',
          'show',
          'synopsis',
          'title',
          'track',
          'year',
      ],
  }

  # pylint: disable=redefined-builtin
  def __init__(self, format, **kw):
    super().__init__()
    ##try:
    ##  allowed_fields = MetaData.FIELDNAMES[format]
    ##except KeyError:
    ##  # pylint: disable=raise-missing-from
    ##  ##raise ValueError("unsupported target format %r" % (format,))
    ##  allowed_fields = MetaData.FIELDNAMES['mp4']
    ##self.__dict__.update(format=format, allowed_fields=allowed_fields)
    for k, v in kw.items():
      ##if k not in allowed_fields:
      ##  raise ValueError("format %r does not support field %r" % (format, k))
      self[k] = v

  def options(self):
    ''' Compute the FFmpeg -metadata option strings and return as a list.
    '''
    opts = []
    for field_name, value in self.items():
      if value is not None:
        opts.extend(('-metadata', f'{field_name}={value}'))
    return opts

# source specification
#
# src: input source.
#   If `src` is None, pass '-' to ffmpeg(1) as the input path and
#     attach a pipe to its standard input.
#   If `src` is a string it is considered to be a filename and
#     passed to ffmpeg's -i option.
#     Otherwise `src` is considered to be an open file and is attached
#     to ffmpeg's standard input.
#   `srcfmt`: FFmpeg format string. It is required if `src` is None or
#     `src` is an open file.
#
ConversionSource = namedtuple('ConversionSource', 'src srcfmt start_s end_s')

@dataclass(init=False)
class FFmpegSource:
  ''' A representation of an `ffmpeg` input source. '''

  source: Any
  timespans: List[Tuple]

  def __init__(self, source, timespans=()):
    self.source = source
    self.timespans = list(timespans)

  def add_as_input(self, ff):
    ''' Add as an input to `ff`.
        Return `None` if `self.source` is a pathname,
        otherwise return the file descriptor of the data source.

        Note: because we rely on `ff.input('pipe:')` for nonpathnames,
        you can only use a nonpathname `FFmpegSource` for one of the inputs.
        This is not checked.
    '''
    src = self.source
    if isinstance(src, int):
      fd = src
      ff.input('pipe:')
    elif isinstance(src, str):
      try:
        host, hostpath = src.split(':', 1)
      except ValueError:
        if not isfilepath(src):
          # pylint: disable=raise-missing-from
          raise ValueError("not a file: %r" % (src,))
        ff.input(src)
        fd = None
      else:
        if '/' in host:
          if not isfilepath(src):
            raise ValueError("not a file: %r" % (src,))
          ff.input(src)
          fd = None
        else:
          # get input from an ssh pipeline
          P = pipefrom(
              ['ssh', '-b', '--', host, f'exec cat {shlex.quote(hostpath)}'],
              text=False,
          )
          fd = P.stdout.fileno()
          ff = ff.input('pipe:')
          timespans = src.timespans
          if timespans:
            ffin = ff
            ff = ffmpeg.concat(
                *map(
                    lambda timespan: ffin.
                    trim(start=timespan[0], end=timespan[1]), timespans
                )
            )
    return fd

  @classmethod
  def promote(cls, source):
    ''' Promote `source` to an `FFmpegSource`. '''
    if not isinstance(source, cls):
      source = cls(source)
    return source

# A mapping of ffmpeg codec_name values to default converted names.
# If there's no entry here, use copy mode.
DEFAULT_CONVERSIONS = {
    'audio/aac_latm': 'aac',
    'audio/mp2': 'aac',
    'audio/pcm_s16le': 'aac',
    'video/mpeg2video': 'h264',
}
DEFAULT_MEDIAFILE_FORMAT = 'mp4'

# pylint: disable=too-many-branches,too-many-locals,too-many-statements
@uses_fstags
@typechecked
def convert(
    *srcs,
    dstpath: str,
    doit: bool = True,
    dstfmt: str | None = None,
    ffmpeg_exe: str | None = None,
    fstags: FSTags,
    conversions: dict | None = None,
    metadata: Optional[dict] = None,
    timespans=(),
    overwrite: bool = False,
    acodec: str | None = None,
    vcodec: str | None = None,
    deinterlace: str | akw = akw('bwdif', mode=0),
    extra_opts: dict | None = None,
) -> List[str]:
  ''' Transcode video to `dstpath` in FFMPEG compatible `dstfmt`.

      Parameters:
      * `srcs`: the positional parameters specify source files
      * `doit`: optional flag (default `True`); do not procude the output if false
      * `dstfmt`: optional destination format
      * `ffmpeg_exe`: optional `ffmepg` executable
      * `conversions`: optional format conversions
      * `metadata`: an optional mapping of metadata values
      * `timespans`: optional timespans to select form the sources
      * `overwrite`: optional flag (default `False`); if true allow overwriting an existing destination file
      * `acodec`: optional target audio codec
      * `vcodec`: optional target video codec
      * `deinterlace`: deinterlace interlaced video, default `bwdif`, mode `0`
      * `extra_opts`: an optional mapping of additional ffmpeg output options
  '''
  # TODO: append mode? original formats are kept with the desired formats added as additional streams
  # TODO: -timestamp iso-datetime of the recording
  if timespans:
    raise ValueError('timespans not supported')
  if conversions is None:
    conversions = DEFAULT_CONVERSIONS
  if isinstance(deinterlace, str):
    deinterlace = akw(deinterlace, mode=0)
  if metadata is None:
    metadata = {}
  if not srcs:
    raise ValueError("no srcs")
  if dstfmt is None:
    dstfmt = DEFAULT_MEDIAFILE_FORMAT
  if ffmpeg_exe is None:
    ffmpeg_exe = os.environ.get(FFMPEG_EXE_ENVVAR, FFMPEG_EXE_DEFAULT)
  ff_argv = [
      ffmpeg_exe,
      ('-loglevel', 'repeat+error'),
      ## '-strict',
      ## '-2,
      '-nostdin',
      ##'-copy_unknown',
      '-ignore_unknown',
      overwrite and '-y',
  ]
  dst_argv = []
  if acodec is not None:
    dst_argv.append(('-codec:a', acodec))
  if vcodec is not None:
    dst_argv.append(('-codec:v', vcodec))
  for src_i, src in enumerate(srcs):
    with Pfx("src #%d %s", src_i, src, print=True):
      src_argv = []
      probed = ffprobe(src)
      streams_by_codec_type = defaultdict(list)
      for stream_i, stream in enumerate(probed.streams):
        with Pfx("stream %d %s", stream_i, stream):
          codec_type = stream.get('codec_type', 'unknown')
          typed_streams = streams_by_codec_type[codec_type]
          stream_type_i = len(typed_streams)
          typed_streams.append(stream)
          # https://ffmpeg.org/ffmpeg.html#Stream-specifiers-1
          stream_specifier = f'{src_i}:{codec_type[0]}:{stream_type_i}'
          print(f'{stream_specifier=}')
          codec_key = stream.get('codec_name', stream.codec_tag)
          conv_key = f'{codec_type}/{codec_key}'
          print(stream_i, stream)
          with Pfx(conv_key, print=True):
            map_arg = stream_specifier
            conv_codec = 'copy'
            vfilters = []
            if codec_type == 'audio':
              if acodec is None:
                conv_codec = conversions.get(conv_key, 'copy')
              else:
                conv_codec = acodec
            elif codec_type == 'video':
              if vcodec is None:
                conv_codec = conversions.get(conv_key, 'copy')
              else:
                conv_codev = vcodec
              if deinterlace:
                field_order = stream.get('field_order')
                if field_order in ('progressive', 'unknown'):
                  pass
                else:
                  filter_name, = deinterlace.args
                  if field_order == 'tt':
                    deinterlace.kwargs.setdefault('parity', 0)
                  elif field_order == 'bt':
                    deinterlace.kwargs.setdefault('parity', 1)
                  else:
                    warning(f'deinterlace: unknown {field_order=}')
                    filter_name = None
                  if filter_name is not None:
                    vfilter = (
                        f'{filter_name}='
                        f'{":".join((f"{k}={v}" for k,v in deinterlace.kwargs.items()))}'
                    )
                    vfilters.append(vfilter)
            elif codec_type == "subtitle":
              if codec_key == "dvb_teletext":
                warning(f'suppress {conv_key=}')
                map_arg = None
            else:
              warning(f'unhandled {codec_type=}, no mapping')
              map_arg = None
          if map_arg is not None:
            dst_argv.append(('-map', map_arg))
            if not map_arg.startswith('-'):
              if vfilters:
                assert codec_type == 'video'
              for vfilter in vfilters:
                dst_argv.append(('-filter:v', vfilter))
      src_argv.append(('-i', src))
      ff_argv.extend(src_argv)
  ffmeta_kw = dict(probed.format.get('tags', {}))
  ffmeta_kw.update(metadata)
  dst_argv.extend(
      ('-metadata', f'{meta_key}={meta_value}')
      for meta_key, meta_value in ffmeta_kw.items()
  )
  dst_argv.append(dstpath)
  ff_argv.extend(dst_argv)
  ff_argv = prep_argv(ff_argv)
  print_argv(*ff_argv, fold=True)
  if doit:
    fstags[dstpath]['ffmpeg.argv'] = ff_argv
    run(ff_argv)
  return ff_argv

def ffprobe_json(
    input_file, *, check=True, doit=True, ffprobe_exe='ffprobe', quiet=False
):
  ''' Run `ffprobe -print_format json` on `input_file`,
      return format, stream, program and chapter information
      as an `AttrableMapping` (a `dict` subclass).
  '''
  argv = [
      ffprobe_exe, '-v', '0', '-print_format', 'json', '-show_format',
      '-show_streams', '-show_programs', '-show_chapters', '-i', input_file
  ]
  if not doit:
    print_argv(*argv, indent="+ ", end=" |\n")
    return {}
  cp = run(argv, doit=doit, capture_output=True, check=check, quiet=quiet)
  errs = cp.stderr.decode('utf-8', errors='replace')
  if errs:
    print(errs, end=('' if errs.endswith('\n') else '\n'), file=sys.stderr)
  probed = json.loads(cp.stdout.decode('utf-8'))
  return probed

def ffprobe(input_file, **ffprobe_json_kw):
  return attrable(ffprobe_json(input_file, **ffprobe_json_kw))

class _FFProtocolArgument:  ## (Template):

  _subclass_by_protocol = {}

  @classmethod
  def __init_subclass__(cls, *, protocol=None, **is_kw):
    if protocol is None:
      protocol = cls.DEFAULT_PROTOCOL
    subclass_map = cls._subclass_by_protocol
    assert protocol not in subclass_map
    subclass_map[protocol] = cls
    super().__init_subclass__(**is_kw)

  @typechecked
  @require(
      lambda self, protocol: protocol in self.__class__._subclass_by_protocol
  )
  def __init__(
      self, protocol: str, source: str, fspaths: list[str]
  ):
    self.protool = protocol
    self.source = source
    self.fspaths = fspaths

  def __str__(self):
    return f'{self.__class__.__name__}:{self.source!r}'

  @staticmethod
  def protocol_factory(func):
    protocol = func.__name__.removeprefix('from_').removesuffix('_protocol')
    return default_params(func, protocol=protocol)

  @classmethod
  def from_str(cls, source: str, *, protocol=None, spec=None) -> Self:
    ''' Parse a `proto:spec' FFMPEG protocol specification such as
        an input or output argument.
        Return a `_FFProtocolArgument` instance.
        Unrecognised protocol names raise `ValueError`.
        Nonprotocol strings are treated as filenames, and return a
        `'file'` `_FFProtocolArgument` instance.
    '''
    if protocol is None:
      if source[:1].isalpha():
        # look for protocol:spec
        try:
          protocol, tail = source.split(':', 1)
        except ValueError:
          protocol = 'file'
        else:
          if not protocol.isalpha():
            protocol = 'file'
          elif spec is not None:
            raise ValueError(
                'may not specify spec while deriving the protocol from source'
            )
          else:
            spec = tail
      else:
        protocol = 'file'
    subclass = cls._subclass_by_protocol[protocol]
    if spec is None:
      spec = source
    return subclass.from_str(source, protocol=protocol, spec=spec)

class ConcatProtocol(_FFProtocolArgument):

  DEFAULT_PROTOCOL = 'concat'

  @classmethod
  def from_str(cls, source: str, *, protocol=None, spec=None):
    ''' A `concat:fspath|fspath|...` protocol string.
    '''
    if protocol is None:
      protocol = cls.DEFAULT_PROTOCOL
    if spec is None:
      spec = source
    return cls(protocol, source, spec.split('|'))

class FileProtocolArgument(_FFProtocolArgument):
  DEFAULT_PROTOCOL = 'file'

  @classmethod
  def from_str(cls, source: str, *, protocol=None, spec=None):
    ''' A `file:fspath` protocol string.
    '''
    if protocol is None:
      protocol = cls.DEFAULT_PROTOCOL
    if spec is None:
      spec = source
    return cls(protocol, source, [spec])

  def map_fspath(self, fspath, mapped_fspath):
    try:
      mapped_fspath0 = self._fspath_map[fspath]
    except KeyError:
      self._fspath_map[fspath] = mapped_fspath
    else:
      if mapped_fspath != mapped_fspath0:
        warning(
            f'{self}: {fspath=} is already mapped to {mapped_fspath0!r}, not mapping to {mapped_fspath!r}'
        )

@pfx
@typechecked
def ffmpeg_docker(
    *ffmpeg_args: Iterable[str],
    docker_run_opts: Optional[Union[List[str], Mapping]] = None,
    doit: Optional[bool] = None,
    quiet: Optional[bool] = None,
    ffmpeg_exe: Optional[str] = None,
    image: Optional[str] = None,
    output_hostdir: Optional[str] = None,
) -> Optional[CompletedProcess]:
  ''' Invoke `ffmpeg` using docker.
  '''
  ffmpeg_args: List[str] = list(ffmpeg_args)
  if docker_run_opts is None:
    docker_run_opts = []
  if ffmpeg_exe is None:
    ffmpeg_exe = FFMPEG_DOCKER_EXE_DEFAULT
  if image is None:
    image = os.environ.get(
        FFMPEG_DOCKER_IMAGE_ENVVAR, FFMPEG_DOCKER_IMAGE_DEFAULT
    )
  DR = DockerRun(image=image)
  DR.popopts(docker_run_opts)
  if docker_run_opts:
    raise ValueError(f'unparsed docker_run args: {docker_run_opts!r}')
  # parse ffmpeg options in order to extract the input and output files
  ffmpeg_argv = [ffmpeg_exe]
  while ffmpeg_args:
    arg = ffmpeg_args.pop(0)
    with Pfx(arg):
      if arg == '':
        raise ValueError("invalid empty outfile")
      if arg == '-':
        # output to stdout
        ffmpeg_argv.append(arg)
      elif not arg.startswith('-'):
        # output filename
        protoarg = _FFProtocolArgument.from_str(arg)
        for fspath in protoarg.fspaths:
          protoarg.map_fspath(fspath, DR.add_output(fspath))
          if output_hostdir is None:
            output_hostdir = dirname(fspath)
        ffmpeg_argv.append(protoarg.remapped())
      elif arg == '-i':
        # an input filename
        arg = ffmpeg_args.pop(0)
        if arg == '-':
          # input from stdin
          ffmpeg_argv.extend(['-i', arg])
        else:
          protoarg = _FFProtocolArgument.from_str(arg)
          for fspath in protoarg.fspaths:
            protoarg.map_fspath(fspath, DR.add_input(fspath))
          ffmpeg_argv.extend(['-i', protoarg.remapped()])
      else:
        arg_ = arg[1:]
        # check for singular options
        if arg_ in (
            # information options
            'version',
            'buildconf',
            'formats',
            'muxers',
            'demuxers',
            'devices',
            'codecs',
            'decoders',
            'encoders',
            'bsfs',
            'protocols',
            'filters',
            'pix_fmts',
            'layouts',
            'sample_fmts',
            'dispositions',
            'colors',
            'hwaccels',  # global options
            'report',
            'y',
            'n',
            'ignore_unknown',
            'stats',  # Per-file main options
            'apad',
            'reinit_filter',
            'discard',
            'disposition',  # Video options
            'vn',
            'dn',  # Audio options
            'an',  # Subtitle options
            'sn',
        ):
          ffmpeg_argv.append(arg)
        else:
          ffmpeg_argv.extend([arg, ffmpeg_args.pop(0)])
  DR.output_hostdir = output_hostdir
  return DR.run(*ffmpeg_argv, doit=doit, quiet=quiet)
