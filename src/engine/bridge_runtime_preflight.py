#!/usr/bin/env python3
"""Private, source-free bridge subprocess preflight for IINA-Motion 2V.4.

Only tests a synthetic FFV1 -> FFMS2 -> MVTools -> VSPipe pipeline using
small private temporary files. No user movie, NAS path, IINA.app or global
config is read or changed. Return only fixed diagnostic categories.
"""
from __future__ import annotations
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

BRIDGE_PATH='/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'


def find_ffms_plugin():
    candidates=[]
    for prefix in ('/opt/homebrew/opt/ffms2','/usr/local/opt/ffms2'):
        candidates.extend(Path(prefix).glob('lib/python*/site-packages/vapoursynth/plugins/libffms2.dylib'))
    for file in sorted(candidates, key=lambda x: str(x), reverse=True):
        if file.is_file():return file.parent
    return None


def bridge_environment(parent=None):
    env=dict(os.environ if parent is None else parent)
    env.setdefault('HOME',str(Path.home()))
    env['PATH']=BRIDGE_PATH+(':'+env['PATH'] if env.get('PATH') else '')
    # Finder-launched plugins can inherit a Python runtime override that is
    # incompatible with Homebrew's embedded Python used by VSPipe.
    env.pop('PYTHONHOME',None)
    env.pop('PYTHONPATH',None)
    path=find_ffms_plugin()
    if path:
        old=env.get('VAPOURSYNTH_EXTRA_PLUGIN_PATH','')
        valid=any((Path(part)/'libffms2.dylib').is_file() for part in old.split(os.pathsep) if part)
        if not valid:env['VAPOURSYNTH_EXTRA_PLUGIN_PATH']=str(path)
    return env


def runtime_environment(config_root, parent=None):
    """Keep VSScript's auto-configuration private and use it for the real worker."""
    env=bridge_environment(parent)
    env['XDG_CONFIG_HOME']=str(config_root)
    config_root.mkdir(mode=0o700,parents=True,exist_ok=True)
    return env


def runtime_fingerprint(env, runtime):
    """Invalidate a successful check when the installed runtime or local tools change."""
    paths = list(runtime.glob('*.py')) + [runtime / 'install-receipt.json']
    for name in ('python3', 'ffmpeg', 'ffprobe', 'vspipe', 'vapoursynth'):
        tool = shutil.which(name, path=env['PATH'])
        if tool is None:
            return None
        paths.append(Path(tool))
    extra = env.get('VAPOURSYNTH_EXTRA_PLUGIN_PATH', '')
    for folder in extra.split(os.pathsep):
        if folder:
            paths.extend(Path(folder).glob('*'))
    for prefix in (Path('/opt/homebrew'), Path('/usr/local')):
        opt = prefix / 'opt'
        paths.extend(opt.glob('*'))
        for package in ('vapoursynth', 'ffms2', 'zimg', 'ffmpeg', 'x264'):
            base = opt / package
            for pattern in ('lib/*.dylib', 'lib*/python*/site-packages/vapoursynth/**/*',
                            'libexec/lib/python*/site-packages/vapoursynth/**/*'):
                paths.extend(p for p in base.glob(pattern) if p.suffix in ('.so', '.dylib'))
    # Homebrew and user plugin paths can coexist. Changes in either invalidate the stamp.
    for folder in (Path.home() / 'Library/Application Support/VapourSynth/plugins',
                   Path.home() / '.local/lib/vapoursynth', Path('/usr/local/lib/vapoursynth'),
                   Path('/opt/homebrew/lib/vapoursynth')):
        paths.extend(folder.glob('*'))
    try:
        signature = sha256(repr((os.uname(), extra, env['PATH'])).encode())
        for path in sorted(set(paths)):
            if not path.exists():
                if path.is_symlink():
                    signature.update(repr((str(path),os.readlink(path))).encode())
                continue
            stat = path.stat()
            signature.update(repr((str(path.resolve()), stat.st_dev, stat.st_ino, stat.st_size,
                                   stat.st_mtime_ns, stat.st_ctime_ns)).encode())
            if path.parent == runtime:
                signature.update(path.read_bytes())
        return signature.hexdigest()
    except OSError:
        return None


def categorize_vspipe(stderr):
    """Whitelist-only diagnosis: never return stderr, paths or source info."""
    s=(stderr or b'').decode('utf-8','replace').lower() if isinstance(stderr,bytes) else str(stderr or '').lower()
    if 'failed to initialize vsscript' in s and ('python executable' in s or 'python library' in s):
        return 'vsscript_python_config'
    if any(x in s for x in ('no module named vapoursynth','modulenotfounderror', 'no module named','importerror','pythonhome','pythonpath')):
        return 'python_dependency'
    if any(x in s for x in ('no attribute with name ffms2','no attribute ffms2','libffms2','failed to load plugin','no such plugin','unknown namespace ffms2','cannot load plugin')):
        return 'ffms2_plugin'
    if any(x in s for x in ('no attribute with name mv','no attribute mv.','mvtools','flowfps','analyse','super()')):
        return 'mvtools_encoding'
    if any(x in s for x in ('permission denied','operation not permitted','permissionerror')):
        return 'permission'
    if any(x in s for x in ('library not loaded','symbol not found','incompatible architecture','dlopen')):
        return 'native_library'
    if any(x in s for x in ('out of memory','memoryerror','bad_alloc','cannot allocate memory')):
        return 'memory_pressure'
    if any(x in s for x in ('failed to open','not found','no such file')):
        return 'source_access'
    return 'vspipe_script_error'


def check_environment(env=None,work_dir=None,check_encoders=False):
    if env is None:
        with tempfile.TemporaryDirectory(prefix='motion-vs-config-',dir=work_dir) as config:
            return check_environment(runtime_environment(Path(config)),work_dir,check_encoders)
    env=dict(env)
    cli=shutil.which('vapoursynth',path=env['PATH'])
    if cli and env.get('XDG_CONFIG_HOME'):
        try:
            subprocess.run([cli,'config'],env=env,stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL,timeout=15)
        except (OSError,subprocess.TimeoutExpired):
            # VSPipe is the authority on whether configuration is usable.
            pass
    ffmpeg=shutil.which('ffmpeg',path=env['PATH'])
    ffprobe=shutil.which('ffprobe',path=env['PATH'])
    vspipe=shutil.which('vspipe',path=env['PATH'])
    if not ffmpeg or not ffprobe or not vspipe:
        return {'ok':False,'code':'missing_executable','stage':'preflight_executables'}
    if not find_ffms_plugin() and not env.get('VAPOURSYNTH_EXTRA_PLUGIN_PATH'):
        return {'ok':False,'code':'ffms2_plugin','stage':'preflight_plugin_path'}
    from experiment2d_r3 import VIRTUAL_SCRIPT
    try:
        with tempfile.TemporaryDirectory(prefix='bridge-selftest-',dir=work_dir) as folder:
            base=Path(folder)
            movie=base/'synthetic.ffv1.mkv'
            synth=subprocess.run([ffmpeg,'-hide_banner','-nostdin','-v','error','-y','-f','lavfi',
                '-i','testsrc2=size=160x90:rate=30000/1001','-t','4','-an',
                '-pix_fmt','yuv420p','-c:v','ffv1',str(movie)],env=env,stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,timeout=35)
            if synth.returncode or not movie.is_file():
                return {'ok':False,'code':'synthetic_ffmpeg','stage':'preflight_synthetic_input'}
            script=base/'motion.vpy'
            script.write_text('SOURCE='+repr(str(movie))+'\nFPS_NUM=30000\nFPS_DEN=1001\nPRE_ROLL=0\nDURATION=2\n'+VIRTUAL_SCRIPT,encoding='utf-8')
            with (base/'frames.y4m').open('wb') as dest:
                run=subprocess.run([vspipe,'-c','y4m',str(script),'-'],env=env,
                    stdout=dest,stderr=subprocess.PIPE,timeout=65)
            if run.returncode:
                return {'ok':False,'code':categorize_vspipe(run.stderr),'stage':'preflight_vspipe',
                        'vspipe_exit_code':run.returncode if -255<=run.returncode<=255 else None}
            with (base/'frames.y4m').open('rb') as frames:
                header=frames.readline(512)
            if b'F60:1 ' not in header+b' ' or (base/'frames.y4m').stat().st_size<2500000:
                return {'ok':False,'code':'vspipe_short_output','stage':'preflight_vspipe_output'}
            if check_encoders:
                output=base/'av.ts'
                mux=subprocess.run([ffmpeg,'-hide_banner','-nostdin','-v','error','-y',
                    '-i',str(base/'frames.y4m'),'-f','lavfi','-i','anullsrc=r=48000:cl=stereo',
                    '-t','1','-c:v','libx264','-preset','ultrafast','-c:a','aac',str(output)],
                    env=env,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=20)
                if mux.returncode:
                    return {'ok':False,'code':'av_encoder_unavailable','stage':'preflight_mux'}
                probe=subprocess.run([ffprobe,'-v','error','-show_entries','stream=codec_name',
                    '-of','csv=p=0',str(output)],env=env,capture_output=True,timeout=10)
                if probe.returncode or not {b'h264',b'aac'} <= set(re.findall(rb'[a-z0-9]+',probe.stdout)):
                    return {'ok':False,'code':'av_encoder_unavailable','stage':'preflight_probe'}
    except subprocess.TimeoutExpired:
        return {'ok':False,'code':'preflight_timeout','stage':'preflight_execution'}
    except (OSError, ValueError) as exc:
        return {'ok':False,'code':'preflight_io','stage':'preflight_execution'}
    return {'ok':True,'code':'runtime_pipeline_verified','stage':'preflight_complete'}
