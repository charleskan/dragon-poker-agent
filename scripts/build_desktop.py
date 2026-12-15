"""Build the local macOS bundle in place. The app never contains private phone data."""
from pathlib import Path
import os
import plistlib
import shutil
import subprocess
from tempfile import TemporaryDirectory

SOURCE=Path('desktop')
TARGET=Path('Drapo.app')
WEB=('index.html','desk.js','desk.css','scenes.js')


def build():
    os.umask(0o077)
    if TARGET.exists():
        old=TARGET/'Contents/Info.plist'
        if (TARGET.is_symlink() or not old.is_file() or
                plistlib.loads(old.read_bytes()).get('CFBundleIdentifier')!='local.drapo.console'):
            raise SystemExit('目標位置已有其他程式。')
        binaries=[TARGET/'Contents/MacOS'/name for name in ('Drapo','ReadText')]
        if (all(b.is_file() and os.access(b,os.X_OK) for b in binaries)
                and max(f.stat().st_mtime for f in [*SOURCE.glob('*'),Path(__file__)])<TARGET.stat().st_mtime):
            check=subprocess.run(['/usr/bin/codesign','--verify','--strict',TARGET],capture_output=True)
            if check.returncode==0:
                return
    cache=Path('private/desktop-build')
    cache.mkdir(mode=0o700,exist_ok=True,parents=True)
    with TemporaryDirectory(dir=cache) as folder:
        tmp=Path(folder)
        bundle=tmp/TARGET
        contents=bundle/'Contents'
        executables=contents/'MacOS'
        resources=contents/'Resources'
        (resources/'web').mkdir(parents=True)
        executables.mkdir()
        shutil.copyfile(SOURCE/'Info.plist',contents/'Info.plist')
        for file in WEB:
            shutil.copyfile(SOURCE/file,resources/'web'/file)
        for name in ('Drapo','ReadText','Icon'):
            path=(tmp if name=='Icon' else executables)/name
            subprocess.run(['/usr/bin/swiftc','-module-cache-path',str(cache/'swift-cache'),
                            '-O',str(SOURCE/(name+'.swift')),'-o',str(path)],check=True)
        icons=tmp/'Drapo.iconset'
        icons.mkdir()
        subprocess.run([tmp/'Icon',icons],check=True)
        subprocess.run(['/usr/bin/iconutil','-c','icns',icons,'-o',resources/'Drapo.icns'],check=True)
        subprocess.run(['/usr/bin/codesign','--force','--sign','-',bundle],check=True)
        subprocess.run(['/usr/bin/codesign','--verify','--strict',bundle],check=True)
        os.utime(bundle,None)
        if TARGET.exists():
            TARGET.rename(tmp/'old.app')
        try:
            bundle.rename(TARGET)
        except BaseException:
            if (tmp/'old.app').exists():
                (tmp/'old.app').rename(TARGET)
            raise


if __name__=='__main__':
    build()
