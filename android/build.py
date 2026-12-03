"""Build test or independently signed release APKs with installed Android SDK tools."""
import argparse
import secrets
import xml.etree.ElementTree as ET
import os
from pathlib import Path
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parent
SDK = Path(os.environ.get('ANDROID_HOME', Path.home() / 'Library/Android/sdk'))
TOOLS = SDK / 'build-tools/35.0.0'
JAR = SDK / 'platforms/android-35/android.jar'
STATE = Path.home() / '.local/state/chatshare-android'
RELEASE_VERSION = '1.0.2'
RELEASE_VERSION_CODE = '9'

def run(*args, env=None):
    subprocess.run([str(a) for a in args], check=True, env=env)

def build(release=False):
    OUT = ROOT / 'build' / ('release' if release else 'test')
    KEY = STATE / ('release.p12' if release else 'development.jks')
    OUT.mkdir(parents=True,exist_ok=True)
    classes = OUT / 'classes'
    classes.mkdir(exist_ok=True)
    # Generated compile-time flag; javac inlines it into the WebView debugging call.
    flag = OUT / 'BuildConfig.java'
    flag.write_text('package tv.chatshare.android; final class BuildConfig { static final boolean DEBUG = '+str(not release).lower()+'; }\n')
    ns='http://schemas.android.com/apk/res/android'
    ET.register_namespace('android',ns)
    tree=ET.parse(ROOT/'AndroidManifest.xml');manifest=tree.getroot()
    manifest.set('{'+ns+'}versionName',RELEASE_VERSION if release else '0.1.5-test')
    manifest.set('{'+ns+'}versionCode',RELEASE_VERSION_CODE if release else '7')
    application=manifest.find('application')
    application.set('{'+ns+'}debuggable','false' if release else 'true')
    application.set('{'+ns+'}label','ChatShare' if release else 'ChatShare 测试版')
    generated=OUT/'AndroidManifest.xml';tree.write(generated,encoding='utf-8',xml_declaration=True)
    run(TOOLS/'aapt', 'package', '-f', '-M', generated, '-S', ROOT/'res', '-A', ROOT/'assets', '-I', JAR, '-F', OUT/'resources.apk')
    run('javac', '-encoding', 'UTF-8', '--release', '8', '-classpath', JAR,
        '-d', classes, *sorted((ROOT/'src').rglob('*.java')), flag)
    run(TOOLS/'d8', '--lib', JAR, '--min-api', '29', '--output', OUT, *sorted(classes.rglob('*.class')))
    with zipfile.ZipFile(OUT/'resources.apk') as src, zipfile.ZipFile(OUT/'unsigned.apk', 'w') as dest:
        for info in src.infolist():
            dest.writestr(info, src.read(info.filename))
        dest.write(OUT/'classes.dex', 'classes.dex')
    run(TOOLS/'zipalign', '-f', '4', OUT/'unsigned.apk', OUT/'aligned.apk')
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    password=STATE/'release-signing.pass'
    if release:
        if KEY.exists()!=password.exists():raise RuntimeError('Incomplete release signing identity; restore the existing pair, do not replace it')
        if not password.exists():
            fd=os.open(password,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'w') as stream:stream.write(secrets.token_urlsafe(48))
        if password.stat().st_mode&0o077:raise RuntimeError('Release signing password must be private (0600)')
        if KEY.exists() and KEY.stat().st_mode&0o077:raise RuntimeError('Release key must be private (0600)')
        storepass=('env:CHATSHARE_RELEASE_SIGNING_PASS',)
        signing_env=dict(os.environ,CHATSHARE_RELEASE_SIGNING_PASS=password.read_text().strip())
        alias='release'
    else:
        storepass=('pass:android',);alias='development';signing_env=None
    if not KEY.exists():
        secret_args=['-storepass:env','CHATSHARE_RELEASE_SIGNING_PASS','-keypass:env','CHATSHARE_RELEASE_SIGNING_PASS'] if release else ['-storepass','android','-keypass','android']
        run('keytool', '-genkeypair', '-keystore', KEY, *secret_args,
            '-alias', alias, '-keyalg', 'RSA', '-keysize', '3072', '-validity', '10000',
            '-dname', 'CN=ChatShare Android Release' if release else 'CN=ChatShare Development', env=signing_env)
        KEY.chmod(0o600)
    apk=OUT/(f'ChatShare-{RELEASE_VERSION}.apk' if release else 'chatshare-test.apk')
    run(TOOLS/'apksigner', 'sign', '--ks', KEY, '--ks-key-alias', alias,
        '--ks-pass', *storepass, '--key-pass', *storepass, '--out', apk, OUT/'aligned.apk', env=signing_env)
    run(TOOLS/'apksigner', 'verify', '--verbose', apk)

if __name__ == '__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--release',action='store_true')
    build(parser.parse_args().release)
