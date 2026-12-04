import argparse
import logging
import shlex
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import List

import yaml

from sifbuilder import builder_logger, APPTAINER
from sifbuilder.statusparser import parse_nmrbox_list, Software


def extract_software(nested: dict) -> List[Software]:
    """
    Flatten a nested defaultdict of shape:
        {software_name: {version: Software(...)}}
    into a list of Software objects.
    """
    return [ software for versions in nested.values() for software in versions.values() ]


def generate_manifest(sif: Path, output: Path) -> None:
    """Read manifest from sif"""
    if not sif.is_file():
        raise FileNotFoundError(sif.as_posix())
    cmd = (APPTAINER.as_posix(), 'exec', sif.as_posix(), 'cat', '/var/lib/dpkg/status')
    cp = subprocess.run(cmd, capture_output=True, text=False, check=False)
    if cp.returncode != 0:
        print(shlex.join(cmd))
        raise ValueError(f"{cp.returncode} {cp.stderr}")
    with NamedTemporaryFile() as scratch:
        scratch.write(cp.stdout)
        mani = parse_nmrbox_list(scratch.name)
        concise = {s.software: s.version for s in extract_software(mani)}
        with open(output, 'w') as out:
            yaml.dump(concise, out, explicit_start=True, explicit_end=True)
    builder_logger.info(f"Generatee {output.as_posix()} from {sif.as_posix()}")


def main():
    logging.basicConfig()
    parser = argparse.ArgumentParser(formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument('sif')

    parser.add_argument('-l', '--loglevel', default='WARN', help="Python logging level")

    args = parser.parse_args()
    builder_logger.setLevel(getattr(logging, args.loglevel))
    generate_manifest(Path(args.sif), Path("manifest.txt"))


if __name__ == "__main__":
    main()
