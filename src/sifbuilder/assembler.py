import argparse
import datetime
import gzip
import io
import logging
import os
import shlex
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import List, Iterable, Any

import argparser_adapter
import yaml
from argparser_adapter import ChoiceCommand, ArgparserAdapter

import sifbuilder
from sifbuilder.sourceinfo import SourceInfo, UnversionedError
from sifbuilder import builder_logger, APPTAINER, generate_manifest


def executable(path, flags):
    # O_CREAT | O_WRONLY => create file for writing
    # 0o755 sets the file mode at creation
    return os.open(path, flags, 0o755)


_TEMPLATE = """BootStrap: localimage
From: {base}

%post
    # runs inside the container before the %appinstall sections
    export DEBIAN_FRONTEND=noninteractive
    apt-get -qq update
    apt-get -qq install {support}
    apt-get -qq update
    apt-get clean

%runscript
    /usr/bin/zcat {readme_path}

%apprun metadata
    echo "{sif} built {built}"
    /usr/bin/zcat {metadata_path}

"""

_ENV = """%environment
    export LC_ALL=C"""

_EKEY = 'env'
_RKEY = 'run'
_LKEY = 'labels'
_HKEY = 'help'
_IKEY = 'install'
_IENVKEY = 'install environment'
_PREKEY = 'pre install'
_POSTKEY = 'post install'

actionchoice = argparser_adapter.Choice("action", True, help='Action:')


class Builder:

    def __init__(self):
        """Parse local status for software. Read config value and determine debian packages to install"""
        self.force = False
        self.nolog = False
        self.build_wrappers = False
        self.pem_key: Path | None = None
        self.run_key: str | None = None
        self.uuid: str | None = None  # nmrbox_sys_id label
        self.software: list[str] = []
        self.apps = {}  # clients from found YAML
        self.commands = {}  # commands execute in sif
        self.software_map = {}  # executable to NMRbox software
        self.configuration_data = []  # record of configuration data for metadata file
        self.software_explorer = True
        self._manifest = None

    @property
    def manifest(self):
        return self._manifest

    @manifest.setter
    def manifest(self,value):
        if value is not None:
            self._manifest = Path(value)

    @property
    def pem_key(self) -> Path | None:
        return self._pem_key

    @pem_key.setter
    def pem_key(self, value):
        if value is not None:
            p = Path(value)
            if not p.is_file():
                raise FileNotFoundError(f"PEM key not found: {p}")
            self._pem_key = p
        else:
            self._pem_key = None

    def _load_directory(self, config: dict, key: str):
        """Get directory out of config, verify parent, and make it"""
        directory = Path(config[key])
        if not directory.is_dir():
            if not directory.parent.is_dir():
                raise FileNotFoundError(f"invalid {key} parent directory {directory.parent.as_posix()}")
            directory.mkdir()
        return directory

    def load(self, primary):
        """load configuration from primary YAML"""
        primary = Path(primary)
        with open(primary) as f:
            aconfig = yaml.safe_load(f)
        self.base = Path(aconfig['base'])
        self._installed = Path(aconfig['installed'])
        self.support_packages = aconfig['support packages']
        self.readme = aconfig['readme']
        self.use_sandbox = aconfig['sandbox build']
        self.files = {}
        for src, dest in aconfig['files'].items():
            source = Path(src)
            if not source.is_absolute():
                source = primary.parent / source
                self.files[source.as_posix()] = dest
        self.metadata = aconfig.get('metadata')
        isolate = aconfig.get('isolate')
        if isinstance(isolate, str):
            isolate = [isolate]
        elif isolate is not None and not isinstance(isolate, list):
            raise ValueError("isolate must be a file name or list of file names")
        self.isolate: list[str] | None = isolate
        if self.pem_key is None and (pk := aconfig.get('pemkey')):
            pk_path = Path(pk)
            if not pk_path.is_absolute():
                pk_path = primary.parent / pk_path
            self.pem_key = pk_path
        self.run_key = aconfig.get('runkey')
        if self.pem_key is not None and self.run_key is None:
            raise ValueError("pemkey is specified but runkey is missing from YAML configuration")

        self.wrapper_dir = self._load_directory(aconfig, 'wrappers')
        self.sw_exp_dir = self._load_directory(aconfig, 'software explorer')
        if not self.base.is_file():
            raise FileNotFoundError(f"Invalid base {self.base.as_posix()}")
        self.product = aconfig['product']
        self.defpath = Path(self.product + '.def')
        self.sandbox_path = Path(self.product + '.sandbox/')
        self.sifpath = Path(self.product + '.sif')

    @property
    def installed(self)->Path:
        return self._installed.parent / self.sifpath.name


    @property
    def metadata_name(self) -> str:
        return f"{self.product}.gz"

    @property
    def metadata_path(self) -> str:
        return f"/opt/{self.metadata_name}"

    @property
    def readme_name(self) -> str:
        return f"{self.product}.README.gz"

    @property
    def readme_path(self) -> str:
        return f"/opt/{self.readme_name}"

    def configure(self, yamls: Iterable[str | Path]) -> None:
        """Configure individual software item YAMLS"""
        if not yamls:
            return
        paths = [Path(y) for y in yamls]
        if self.isolate:
            # Only include yamls named in the isolate section (match by file name or path)
            wanted = [Path(i) for i in self.isolate]
            keep = [p for p in paths
                    if any(p.name == w.name and (len(w.parts) == 1 or p.resolve() == w.resolve())
                           for w in wanted)]
            missing = [w.as_posix() for w in wanted
                       if not any(p.name == w.name for p in keep)]
            if missing:
                raise ValueError(f"isolate yaml(s) not found: {','.join(missing)}")
            builder_logger.info(f"isolate: using {len(keep)} of {len(paths)} yaml files")
            paths = keep
        bad = [m for m in paths if not m.is_file()]
        if bad:
            raise ValueError(f"Missing yaml file {','.join(b.as_posix() for b in bad)}")
        skipped: list[str] = []
        for p in paths:
            builder_logger.debug(f"Evaluate {p.as_posix()}")
            try:
                with open(p) as f:
                    dc = yaml.safe_load(f)
                    if dc.get('sifassembly', False):
                        try:
                            dc['_origin'] = SourceInfo.parse(p).ident(force=self.force)
                        except UnversionedError:
                            if not self.force:
                                raise
                            builder_logger.warning(f"Including unversioned {p.as_posix()} (--force)")
                            dc['_origin'] = f'{p.resolve().as_posix()} (unversioned)'
                        builder_logger.info(f"Reading {p.as_posix()}")
                        self.configuration_data.append(dc)
            except Exception as e:
                builder_logger.warning(f"SKIPPING {p.as_posix()}: {e}")
                skipped.append(p.as_posix())
        if skipped:
            builder_logger.warning(f"{len(skipped)} yaml file(s) NOT included in build:\n    "
                                   + "\n    ".join(skipped))
        ordered = {c['app']: c for c in self.configuration_data}
        for appname in sorted(ordered.keys()):
            app_cfg = ordered[appname]
            cmdn = app_cfg['app']
            self.apps[cmdn] = (app_d := {})
            app_d['_origin'] = app_cfg['_origin']
            pkgs = app_cfg.get('packages', None)
            f: io.StringIO
            # optional hooks, only meaningful together with packages:
            #   install environment: {VAR: value}  exported before the apt-get (e.g. PIP_CONSTRAINT)
            #   pre install: [shell lines]         run before the apt-get
            #   post install: [shell lines]        run after the apt-get
            install_env = app_cfg.get(_IENVKEY, {})
            pre_install = app_cfg.get(_PREKEY, [])
            post_install = app_cfg.get(_POSTKEY, [])
            if not isinstance(install_env, dict):
                raise ValueError(f"{appname}: '{_IENVKEY}' must be a mapping")
            if isinstance(pre_install, str):
                pre_install = [pre_install]
            if isinstance(post_install, str):
                post_install = [post_install]
            for key, lines in ((_PREKEY, pre_install), (_POSTKEY, post_install)):
                if not isinstance(lines, list) or not all(isinstance(x, str) for x in lines):
                    raise ValueError(f"{appname}: '{key}' must be a list of shell command strings "
                                     f"(quote items containing ': ')")
            if (install_env or pre_install or post_install) and not pkgs:
                raise ValueError(f"{appname}: '{_IENVKEY}'/'{_PREKEY}'/'{_POSTKEY}' require 'packages'")
            if pkgs:
                with io.StringIO() as f:
                    for env, value in install_env.items():
                        print(f'    export {env}={shlex.quote(str(value))}', file=f)
                    for line in pre_install:
                        print(f'    {line}', file=f)
                    print(f"    apt-get -qq install {' '.join(pkgs)}", file=f)
                    for line in post_install:
                        print(f'    {line}', file=f)
                    print("    apt-get clean", file=f)
                    app_d[_IKEY] = f.getvalue()

            edict = app_cfg.get("environment", {})
            if edict:
                with io.StringIO() as f:
                    for env, value in edict.get('set', {}).items():
                        print(f'    export {env}={shlex.quote(str(value))}', file=f)
                    for env, value in edict.get('append', {}).items():
                        print(f'    export {env}=${env}:{value}', file=f)
                    app_d[_EKEY] = f.getvalue()
            if (rspec := app_cfg.get("run", None)) is not None:
                if isinstance(rspec, dict):
                    for cmd, path_in_sif in rspec.items():
                        self.commands[cmd] = path_in_sif
                elif isinstance(rspec, str):
                    self.commands[cmdn] = rspec
                else:
                    raise ValueError(f"Unsuported {_RKEY} {type(rspec)}")
            labels = app_cfg.get("labels", {})
            if labels:
                with io.StringIO() as f:
                    for env, value in labels.items():
                        print(f'    {env} {value}', file=f)
                    app_d[_LKEY] = f.getvalue()
            help = app_cfg.get('help', [])
            if help:
                with io.StringIO() as f:
                    for h in help:
                        print(f'    {h}', file=f)
                    app_d[_HKEY] = f.getvalue()
            if (sw := app_cfg.get('software')) is not None:
                if isinstance(sw, dict):
                    for path_in_sif, software in sw.items():
                        software = software.upper()
                        self.software.append(software)
                        self.software_map[software] = path_in_sif
                else:
                    if not isinstance(sw, str):
                        raise ValueError(f"software must be dictionary or str. Error in {cmdn} {sw}")
                    sw = sw.upper()
                    self.software.append(sw)
                    self.software_map[sw] = cmdn

    @ChoiceCommand(actionchoice)
    def version(self):
        print(sifbuilder.__version__)

    @ChoiceCommand(actionchoice)
    def generate_def(self):
        """generate def file"""
        if self.defpath.exists() and not self.force:
            raise ValueError(f"{self.defpath.as_posix()} already present")
        builder_logger.info(f"generating {self.defpath.as_posix()}")
        with open(self.defpath, 'w') as f:
            # installs = set()
            built = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%b-%d")
            header = _TEMPLATE.format(base=self.base,
                                      sif=self.sifpath.name,
                                      support=' '.join(self.support_packages),
                                      metadata_path=self.metadata_path,
                                      readme_path=self.readme_path,
                                      built=built)
            print(header, file=f)
            print('%files', file=f)
            print(f'    {self.metadata_name} {self.metadata_path}', file=f)
            print(f'    {self.readme_name} {self.readme_path}', file=f)
            for src, dest in self.files.items():
                print(f'    {src} {dest}', file=f)
            print(file=f)
            self.add_environment(f)
            self._add_sys_labels(f)
            for app, data in self.apps.items():
                for scifkey in (_IKEY, _LKEY, _EKEY, _HKEY):
                    if (stanza := data.get(scifkey, None)) is not None:
                        print(f'\n%app{scifkey} {app}', file=f)
                        print(stanza, file=f)
            #        if scifkey == _IKEY:
            #            installs.add(app)

            for cmd, path in self.commands.items():
                assert cmd.strip() == cmd
                #                if cmd not in installs:
                #                    print(f'\n%appinstall {cmd}', file=f)
                #                    print(f'    :', file=f)
                print(f'\n%apprun {cmd}', file=f)
                print(f'   exec {path} "$@"', file=f)
            self._add_help(f)

        print(f"Wrote {self.defpath}")
        self.gen_swe()

    def add_environment(self, f):
        """Add environment setting from config, if any"""
        print(_ENV, file=f)

    def _add_sys_labels(self, f):
        """Add source labels and info about embedded exes %labels and our metadata file"""
        print('\n%labels', file=f)
        print(f'    org.nmrbox.software {",".join(self.software)}', file=f)
        if self.uuid is None:
            self.uuid = str(uuid.uuid4())
            builder_logger.info(f"generated nmrbox_sys_id {self.uuid}")
        print(f'    nmrbox_sys_id {self.uuid}', file=f)
        executables = {}
        for cmd, path in self.commands.items():
            executables[cmd] = path
        metadata = {'software': list(self.software), 'executables': executables,
                    'configuration': self.configuration_data}
        with gzip.open(self.metadata_name, 'wt', encoding='utf-8') as mf:
            yaml.dump(metadata, mf, width=float("inf"), default_flow_style=False, explicit_start=True,
                      explicit_end=True)
        with gzip.open(self.readme_name, 'wt', encoding='utf-8') as mf:
            mf.write(self.readme)

    def _add_help(self, f):
        print('\n%help', file=f)
        print('    The Ubuntu20 of the following NMRbox software is present', file=f)
        for sw in self.software:
            print(f"      - {sw.upper()}", file=f)

    def _check_paths(self, *, caller_is_sandbox: bool):
        """Check paths, raise error or overwrite, depending on self.force"""
        if not APPTAINER.is_file():
            raise ValueError(f"{APPTAINER.as_posix()} not found. Install apptainer debian package")
        if not self.defpath.is_file() or self.force:
            self.generate_def()
        if self.use_sandbox and not caller_is_sandbox:  # avoid recursive call
            if not self.sandbox_path.is_dir() or self.force:
                self.sandbox()
        if self.sifpath.exists():
            if not self.force:
                raise ValueError(f"{self.sifpath.as_posix()} already present")
            if self.sifpath.is_dir():
                shutil.rmtree(self.sifpath)
            else:
                self.sifpath.unlink()
        self.sifpath.parent.mkdir(exist_ok=True)
        if self.manifest:
            self.manifest.parent.mkdir(exist_ok=True)

    def _run(self, cmd_i, verify: bool = True) -> subprocess.CompletedProcess:
        """Run a command after displaying to user. If verify and error, exit program"""
        cmd = [item.as_posix() if isinstance(item, Path) else item for item in cmd_i]
        print(f"Running: {' '.join(cmd)}")
        if self.nolog:
            cp = subprocess.run(cmd)
        else:
            sname = self.sifpath.name
            ts = datetime.datetime.now().strftime(f"log-{sname}-%b%d-%H_%M_%S")
            with open(ts, 'w') as logfile:
                print(f"logging to {logfile.name}")
                cp = subprocess.run(cmd, stdout=logfile, stderr=subprocess.STDOUT)
        if cp.returncode != 0:
            print(f"Returned: {cp.returncode}")
            sys.exit(cp.returncode)
        return cp


    @ChoiceCommand(actionchoice)
    def sif(self):
        """Build single sif from def file"""
        #
        # Build via sandbox or directly from sif depending on YAML configuration
        #
        self._check_paths(caller_is_sandbox=False)
        if self.build_wrappers:
            self.wrappers()
        cmd = [APPTAINER, 'build']
        if (uid := os.geteuid()) != 0:
            builder_logger.debug(f"uid is {uid}, adding fakeroot")
            cmd.append('--fakeroot')
        if self.pem_key is not None:
            cmd.extend(('--pem-path', self.pem_key))
        if self.use_sandbox:
            cmd.extend((self.sifpath, self.sandbox_path))
        else:
            cmd.extend((self.sifpath, self.defpath))
        self._run(cmd)
        if self.manifest is not None:
            assert isinstance(self.manifest,Path)
            generate_manifest(self.sifpath,self.manifest)


    @ChoiceCommand(actionchoice)
    def sandbox(self):
        """Build writable sandbox directory from def file"""
        self._check_paths(caller_is_sandbox=True)
        self._run((APPTAINER, 'build', '--sandbox', self.sandbox_path, self.defpath))

    @ChoiceCommand(actionchoice)
    def wrappers(self):
        """Generate wrappers to invoke app in container"""
        sif_path = self.installed.as_posix()
        for command in self.commands.keys():
            wfile = self.wrapper_dir / command
            if wfile.is_file() and not self.force:
                builder_logger.warning(f"{wfile.as_posix()} exists")
                continue
            with open(wfile, 'w', opener=executable) as f:
                print('#!/bin/bash', file=f)
                pem_arg = f'--pem-path {self.run_key} ' if self.run_key else ''
                print(f'exec {APPTAINER} run {pem_arg}--app {command} {sif_path} "$@"', file=f)
            builder_logger.info(f"Generated {wfile.as_posix()}")

    @ChoiceCommand(actionchoice)
    def gen_swe(self):
        """Generarate software explorer files"""
        if self.software_explorer:
            for sw, cmd in self.software_map.items():
                with open(self.sw_exp_dir / sw.upper(), 'w') as f:
                    print("# nmrbox 20 subsystem", file=f)
                    ytext = yaml.dump([cmd], explicit_start=True, explicit_end=True)
                    print(ytext, file=f)

    @ChoiceCommand(actionchoice)
    def validatesif(self):
        if not self.sifpath.is_file():
            raise FileNotFoundError(self.sifpath.as_posix())
        bad = False
        for command, path in self.commands.items():
            cmd = ('/usr/bin/sudo', APPTAINER.as_posix(), 'exec', self.sifpath.as_posix(), 'ls', path)
            builder_logger.debug(f"Running {cmd}")
            cp = subprocess.run(cmd, text=True, capture_output=True)
            if cp.returncode != 0:
                bad = True
                builder_logger.warning(f"Run check failed for {command} {path}")
            else:
                builder_logger.info(f"{command} {path} good")
        if bad:
            raise ValueError("Run command not found in sif")


@dataclass
class ParseSpec:
    directories: Iterable[str]
    depth: int


@dataclass
class ParseOut:
    yamls: Iterable[Path]


class _DirectoryParser:
    """Helper to find YAMLS"""

    def __init__(self, p: ParseSpec):
        self.spec = p
        self.yamls: List[Path] = []

    def _parse(self, directories, depth):
        for dpath in directories:
            if not dpath.is_dir():
                raise ValueError(f"{dpath.as_posix()} is not a directory")
            for p in Path(dpath).glob('*yaml'):
                self.yamls.append(p)
            if depth > 0:
                subs = [d for d in dpath.iterdir() if d.is_dir()]
                self._parse(subs, depth - 1)

    def parse(self) -> List[Path]:
        """Find and return YAMLS"""
        if self.spec.directories:
            dpaths = [Path(d) for d in self.spec.directories]
            self._parse(dpaths, self.spec.depth)
            if len(set(self.yamls)) != len(self.yamls):
                raise ValueError(f"Duplicate file name? {','.join(self.yamls)}")
            return self.yamls


class CopyParser(argparse.ArgumentParser):
    """Parse that copies options from argsparse.Namespace to client object"""

    def __init__(self, *args, **kwargs):
        self.copy = []
        super().__init__(*args, **kwargs)

    def add_argument(self, *args, **kwargs):
        if (is_copy := kwargs.get('copy', False)):
            del kwargs['copy']
        f = super().add_argument(*args, **kwargs)
        if is_copy:
            self.copy.append(f.dest)
        return f

    def parse_args(self, *args, **kwargs) -> argparse.Namespace:
        self.ns = super().parse_args(*args, **kwargs)
        return self.ns

    def transfer(self, client: Any) -> None:
        """Set attributes of arguments marked copy"""
        for field in self.copy:
            setattr(client, field, getattr(self.ns, field))


def main():
    logging.basicConfig()
    parser = CopyParser(formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument('primary', help="primary configuration file")
    builder = Builder()
    adapter = ArgparserAdapter(builder)
    adapter.register(parser)
    parser.add_argument('-d', '--directory', action='append', help="Directory to scan for yamls")
    parser.add_argument('--depth', type=int, default=0, help="How far to descond into directories looking for yamls")
    parser.add_argument('-l', '--loglevel', default='WARN', help="Python logging level")
    parser.add_argument('--force', action='store_true', help="Overwrite existing def and sif; include yamls that are unversioned or not committed",
                        copy=True)
    parser.add_argument('--nolog', action='store_true', help="Apptainer output to stdout/stderr instead of log files",
                        copy=True)
    parser.add_argument('--no_wrappers', dest='build_wrappers', action='store_false',
                        help="Skip building wrappers'", copy=True)
    parser.add_argument('--no-software-explorer', action='store_false', dest='software_explorer',
                        help="Skip building software explorer drop-ins", copy=True)
    parser.add_argument('--manifest', help="Generate manifest file", copy=True)
    parser.add_argument('--sifname', help="Override output sif filename")
    parser.add_argument('--uuid', type=lambda v: str(uuid.UUID(v)), copy=True,
                        help="nmrbox_sys_id label value (default: generate random UUID)")

    args = parser.parse_args()
    builder_logger.setLevel(getattr(logging, args.loglevel))
    parser.transfer(builder)
    dp = _DirectoryParser(ParseSpec(args.directory, args.depth))
    yamls = dp.parse()
    builder.load(args.primary)
    if args.sifname:
        builder.sifpath = Path(args.sifname)
    builder.configure(yamls)

    adapter.call_specified_methods(args)


if __name__ == "__main__":
    main()
