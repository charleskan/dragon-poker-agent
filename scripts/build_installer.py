"""Build a private, single-release Android PackageInstaller client for the two original APKs."""
import hashlib
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import zipfile

from scripts.prepare_phone import HASHES, ROOT, verify

SDK = Path.home()/'Library/Android/sdk'
TOOLS = SDK/'build-tools/33.0.0'
JAVA = Path('/Applications/Android Studio.app/Contents/jre/Contents/Home')
JAR = SDK/'platforms/android-34/android.jar'
SRC = Path('installer')
OUT = ROOT/'installer'
APK = OUT/'DrapoLocalInstaller.apk'
INSTALLER = 'local.drapo.splitinstaller'
ASSETS = ('assets/base.apk', 'assets/config.arm64_v8a.apk')


def check_bundle(path=APK):
    env = dict(os.environ, JAVA_HOME=str(JAVA))
    subprocess.run([TOOLS/'apksigner','verify',path],env=env,check=True)
    badge = subprocess.check_output([TOOLS/'aapt','dump','badging',path],text=True)
    if not badge.startswith("package: name='" + INSTALLER + "' versionCode='1' "):
        raise ValueError('Unexpected installer package')
    perms = [s for s in badge.splitlines() if s.startswith('uses-permission')]
    if perms != ["uses-permission: name='android.permission.REQUEST_INSTALL_PACKAGES'"]:
        raise ValueError('Unexpected permissions')
    with zipfile.ZipFile(path) as archive:
        for asset,expected in zip(ASSETS,HASHES.values(),strict=True):
            if archive.getinfo(asset).compress_type != zipfile.ZIP_STORED:
                raise ValueError('APK is compressed')
            with archive.open(asset) as f:
                if hashlib.file_digest(f,'sha256').hexdigest()!=expected:
                    raise ValueError('Unexpected payload')
    with path.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def build():
    os.umask(0o077)
    parts=verify()
    OUT.mkdir(mode=0o700,parents=True,exist_ok=True)
    env=dict(os.environ, JAVA_HOME=str(JAVA), LOCAL_INSTALL_PASS=secrets.token_urlsafe(28))
    def run(*args):
        subprocess.run(list(args),env=env,check=True,timeout=90)
    with tempfile.TemporaryDirectory(dir=OUT) as dirname:
        d=Path(dirname)
        classes,dex=d/'classes',d/'dex'
        classes.mkdir()
        dex.mkdir()
        run(JAVA/'bin/javac','-encoding','UTF-8','-source','8','-target','8',
            '-classpath',JAR,'-d',classes,SRC/'MainActivity.java')
        run(TOOLS/'d8','--min-api','32','--lib',JAR,'--output',dex,
            *sorted(classes.rglob('*.class')))
        run(TOOLS/'aapt2','link','-I',JAR,'--manifest',SRC/'AndroidManifest.xml','-o',d/'raw.apk')
        with zipfile.ZipFile(d/'raw.apk','a',compression=zipfile.ZIP_STORED) as archive:
            archive.write(dex/'classes.dex','classes.dex')
            for file,asset in zip(parts,ASSETS,strict=True):
                archive.write(file,asset)
        run(TOOLS/'zipalign','4',d/'raw.apk',d/'aligned.apk')
        # One-use key only signs this helper. The publisher's signatures remain untouched.
        run(JAVA/'bin/keytool','-genkeypair','-keystore',d/'one-use.p12','-storetype','PKCS12',
            '-alias','lab','-storepass:env','LOCAL_INSTALL_PASS','-keypass:env','LOCAL_INSTALL_PASS',
            '-keyalg','RSA','-keysize','2048','-validity','3650','-dname','CN=Drapo Local Installer','-noprompt')
        run(TOOLS/'apksigner','sign','--ks',d/'one-use.p12','--ks-pass','env:LOCAL_INSTALL_PASS',
            '--ks-key-alias','lab','--out',d/'signed.apk',d/'aligned.apk')
        digest=check_bundle(d/'signed.apk')
        os.replace(d/'signed.apk',APK)
        (OUT/'installer.sha256').write_text(digest+'\n')
        print('Installer and original APKs verified',APK,APK.stat().st_size,'bytes')


if __name__=='__main__':
    build()
