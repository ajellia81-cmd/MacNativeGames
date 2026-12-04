"""Read files from either a verified RomFS image or a verified stream selection."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import PurePosixPath


@contextmanager
def open_romfs_assets(folder):
    manifest = json.loads((folder / 'index.json').read_text())
    if manifest.get('status') != 'pass':
        raise ValueError('RomFS has not passed integrity verification')
    entries = {row['path']: row for row in manifest['files']}
    layout = manifest.get('romfs_layout')
    if layout == 'selected-files':
        digests = manifest.get('selected_sha256')
        if manifest.get('integrity') != 'BKTR merge; all six IVFC levels verified' or not isinstance(digests, dict):
            raise ValueError('RomFS selection is missing verified file digests')
        files = folder.resolve() / 'files'

        def read_selected(name):
            path = PurePosixPath(name)
            if path.is_absolute() or '..' in path.parts or name != path.as_posix() or name not in digests:
                raise ValueError(f'RomFS file is outside the verified selection: {name}')
            source = files / path
            if source.resolve() != source or not source.is_file():
                raise ValueError(f'Invalid selected RomFS file: {name}')
            size = entries[name]['size']
            with source.open('rb') as stream:
                raw = stream.read(size + 1)
            if len(raw) != size or hashlib.sha256(raw).hexdigest() != digests[name]:
                raise ValueError(f'Selected RomFS file failed integrity verification: {name}')
            return raw

        yield read_selected
    elif layout is None:
        with (folder / 'romfs.bin').open('rb') as image:
            def read_image(name):
                row = entries[name]
                image.seek(row['offset'])
                raw = image.read(row['size'])
                if len(raw) != row['size']:
                    raise ValueError(f'Short RomFS read: {name}')
                return raw

            yield read_image
    else:
        raise ValueError(f'Unknown RomFS layout: {layout}')
