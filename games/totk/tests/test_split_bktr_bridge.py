import hashlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from unittest.mock import patch
from contextlib import ExitStack, redirect_stderr
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'scripts'))
import test_split_7z_reader as archive_fixture
import extract_update_romfs as merger

REPO = HERE.parents[2]
NONE=0xffffffff
SIZE=4096
OFFSET=80
TABLE=128
DIR=struct.pack('<6I',NONE,NONE,NONE,0,NONE,0)
FILE=struct.pack('<IIQQII',0,NONE,0,32,NONE,10)+b'needed.bin'
ROM=bytearray(SIZE)
ROM[:80]=struct.pack('<10Q',80,TABLE,0,TABLE,len(DIR),TABLE,0,TABLE+len(DIR),len(FILE),80)
ROM[TABLE:TABLE+len(DIR)+len(FILE)]=DIR+FILE
ROM[80:112]=b'S'*32

def build_native(root):
    source=(REPO / 'build_app.py').read_text()
    start=source.index('    feature_macros =', source.index('def build_hactool('))
    source=source[start:source.index("        marker = 'int main", start)]
    feature=source.split('"""',2)[1]
    helper=source.split("r'''",1)[1].split("'''",1)[0]
    raw=bytearray(ROM)
    raw[80:112]=bytes(32)
    c=root/'fixture.c'
    c.write_text(feature + """
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
""" + helper + "\nstatic unsigned char image[4096]={" +
    ",".join(map(str,raw[:TABLE+len(DIR)+len(FILE)])) + "};\n" + r"""
int main(int argc, char **argv) {
    const char *base=NULL,*section=NULL;
    for(int i=1;i<argc;i++) {
        if (!strncmp(argv[i],"--basenca=",10)) base=argv[i]+10;
        if (!strncmp(argv[i],"--section0=",11)) section=argv[i]+11;
    }
    assert(base && section && getenv("MNG_BASE_RANGE_FD"));
    assert(!getenv("TOTK_INPUT_INSTALLATION_TOKEN"));
    FILE *input=mng_open_base(base);
    assert(input && fseeko(input,-1,SEEK_END)==0 && fgetc(input)=='S' && fgetc(input)==EOF);
    assert(fseeko(input,1,SEEK_END)!=0);
    assert(fseeko(input,0,SEEK_SET)==0 && fread(image+80,1,32,input)==32);
    fclose(input);
    FILE *out=fopen(section,"wb");
    assert(out && fwrite(image,1,sizeof(image),out)==sizeof(image));
    assert(!fclose(out));
    for(int level=0;level<6;level++) printf("Level %d (GOOD)\n",level);
    return 0;
}
""")
    subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror',c,'-o',root/'native'],check=True)
    return root/'native'

def run(remote=False):
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)
        src=root/'archive'
        src.mkdir()
        archive_fixture.create(src,'lzma2')
        (src/'baseline').unlink()  # Only split volumes exist in the integration run.
        parts=sorted(src.glob('test.7z.*'))
        assert len(parts)==9
        native=build_native(root)
        job=root/'run'
        job.mkdir()
        update=root/'synthetic-update'
        name=b'fixture.nca\0'
        update.write_bytes(b'PFS0'+struct.pack('<IIIQQII',1,len(name),0,0,64,0,0)+name+b'U'*64)
        key=root/'synthetic-empty-keyfile'
        key.touch()
        spec=root/'selections.json'
        spec.write_text(json.dumps(['needed.bin']))
        digest=hashlib.sha256(ROM).hexdigest()
        def allocated(folder):
            return sum(p.stat().st_blocks*512 for p in folder.rglob('*') if p.is_file())
        peaks=[]
        real_pipe=merger.pipe_merge
        def observed(*args):
            *prefix,fn, inherited=args
            def monitor(stream):
                class Meter:
                    def read(self,count):
                        peaks.append(allocated(job))
                        return stream.read(count)
                return fn(Meter())
            value = real_pipe(*prefix, monitor, inherited)
            peaks.append(allocated(job))
            return value
        def inventory(file, entries, _):
            assert len(entries)==1
            _,offset,size=entries[0]
            file.seek(offset)
            assert file.read(1) in (b'S',b'U')
            if remote and isinstance(file, merger.Split7zMember):
                file.seek(0x100)
                assert file.read(4) == b'HEAD'
                file.seek(offset)
                assert file.read(1) == b'S'
            hdr=bytearray(0xc00)
            hdr[0x404]=4
            return [({'nca_offset':offset,'size':size},hdr)]
        options=['extract_update_romfs.py',str(parts[0]),str(update),'--keys',str(key),'--hactool',str(native),
                 '--output',str(job/'out'),'--stream-selection',str(spec),'--expected-size',str(SIZE),
                 '--expected-sha256',digest,'--base-7z-member','fixture.bin','--base-7z-size',str(archive_fixture.SIZE)]
        requests = []
        if remote:
            manifest = job / 'fixture-manifest.json'
            manifest.write_text('{}')
            options[1] = '-'
            options += ['--base-7z-release-manifest', str(manifest)]

            class FixtureRemote:
                sizes = tuple(part.stat().st_size for part in parts)

                def read_range(self, index, offset, length):
                    requests.append((index, offset, length))
                    assert 0 < length <= (4 << 20)
                    with parts[index].open('rb') as volume:
                        volume.seek(offset)
                        return volume.read(length)
        else:
            for volume in parts[1:]:
                options += ['--base-7z-volume', str(volume)]
        old_rename=Path.rename
        def rename(path, target):
            peaks.append(allocated(job))
            return old_rename(path, target)
        telemetry = io.StringIO()
        with ExitStack() as stack:
            for target, name, replacement in (
                (Path, 'rename', rename),
                (merger, 'nca_inventory', inventory),
                (merger, 'program_nca', lambda rows, **_: rows[0]),
                (merger, 'pipe_merge', observed),
                (sys, 'argv', options),
            ):
                stack.enter_context(patch.object(target, name, replacement))
            if remote:
                stack.enter_context(redirect_stderr(telemetry))
                stack.enter_context(patch.dict(os.environ, {'TOTK_INPUT_INSTALLATION_TOKEN': 'fixture-token'}))
                stack.enter_context(patch.object(merger, 'ReleaseVolumeReader', side_effect=lambda *_: FixtureRemote()))
            merger.main()
        if remote:
            metrics = [json.loads(line) for line in telemetry.getvalue().splitlines()]
            assert [row['phase'] for row in metrics] == ['index-merge', 'selection-merge', 'total']
            assert metrics[-1]['requested_blocks'] == len(requests)
            assert metrics[-1]['accepted_compressed_bytes'] == sum(n for _, _, n in requests)
            assert metrics[-1]['decoder_restarts'] >= 1
            print(json.dumps(metrics))
            assert len({index for index, _, _ in requests}) > 1
            assert not list(job.rglob('*.7z.*'))
            print(f'Range transport: {len(requests)} reads, max {max(n for _, _, n in requests)} bytes per read.')
        report=json.loads((job/'out/index.json').read_text())
        assert report['romfs_sha256']==digest and report['files']==[dict(path='needed.bin',offset=80,size=32)]
        assert (job/'out/files/needed.bin').read_bytes()==b'S'*32
        assert not list(job.glob('update-merge-*')) and not list(job.rglob('romfs.bin'))
        print(f'Peak allocated processing disk (including staged update, logs, output): {max(allocated(job),*peaks)} bytes.')
        print(f'Existing split volumes: {allocated(src)} bytes. Synthetic full base: {archive_fixture.SIZE} bytes; no full base or merged image created in processing.')
if __name__=='__main__' and sys.platform=='linux':
    run(remote='--range' in sys.argv[1:])
