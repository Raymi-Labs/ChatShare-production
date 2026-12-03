#!/usr/bin/env python3
"""ChatShare 公益服务管理。无参数打开菜单；--help 查看非交互用法。"""
import argparse
import fcntl
import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent), str(HERE.parent / 'public-slots')]
import drain
import persistent_rollback
import promote_guarded
from github_release import SHA, TAG, GitHub, ReleaseError, extract_source

DEFAULT_ROOT = '/home/ubuntu/chatshare-public-benefit/production'
DEFAULT_TOKEN = '/etc/chatshare-manager/github-token'
COMPONENTS = ('site', 'mirror')
PATHS = {'site': ('carpool/carpool/', 'carpool/Dockerfile', 'carpool/requirements.txt'),
         'mirror': ('mirror-mvp/mirror/', 'mirror-mvp/Dockerfile', 'mirror-mvp/requirements.txt')}


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2), flush=True)


def run(args, cwd=None, *, timeout=1800, check=True):
    env = {k: v for k, v in os.environ.items() if not k.startswith(('PUBLIC_', 'CARPOOL_', 'MIRROR_', 'COMPOSE_', 'DOCKER_'))}
    try:
        result = subprocess.run([str(a) for a in args], cwd=cwd, capture_output=True,
                                text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired):
        raise ReleaseError(f'{args[0]} 执行失败或超时；请检查运行状态后重试') from None
    if check and result.returncode:
        # Docker/config/build errors can contain application env or a proxy token.
        raise ReleaseError(f'{args[0]} 执行失败（退出码 {result.returncode}），未输出可能含秘密的原始日志')
    return result


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + '.tmp-' + secrets.token_hex(4))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.flush(); os.fsync(f.fileno())
    temporary.replace(path)


@contextmanager
def lock(path):
    with Path(path).open('a') as handle:
        os.chmod(path, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReleaseError('已有管理/发布操作正在执行，请等待其完成') from None
        yield


def confirm(message, yes=False):
    if yes:
        return
    if not sys.stdin.isatty():
        raise ReleaseError('非交互写操作需要显式 --yes；可以先用 --dry-run 检查计划')
    if input(message + ' [y/N] ').strip().lower() not in {'y', 'yes'}:
        raise ReleaseError('操作已取消，服务未修改')


def validate_origin(value):
    p = urlsplit(value)
    if p.scheme != 'https' or not p.hostname or p.username or p.password or p.path or p.query or p.fragment:
        raise ReleaseError('域名必须是完整 HTTPS origin，不能含路径或凭据')
    return value


def tree_digest(root):
    digest = hashlib.sha256()
    for path in sorted(Path(root).rglob('*')):
        if path.is_symlink():
            raise ReleaseError('源码缓存包含链接，拒绝构建')
        if path.is_file():
            digest.update(str(path.relative_to(root)).encode() + b'\0')
            digest.update(str(path.stat().st_mode & 0o777).encode() + b'\0')
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


class Manager:
    def __init__(self, root=DEFAULT_ROOT, token_file=DEFAULT_TOKEN, runner=run, github=None):
        self.root = Path(root).resolve()
        self.runner = runner
        self.github = github or GitHub(token_file)
        self.database = self.root / 'site-state/public.sqlite3'
        self.files = ['compose.yml']
        if (self.root / 'compose.cutover.yml').is_file():
            self.files.append('compose.cutover.yml')
        self.project = None

    def command(self, args, **kw):
        return self.runner(args, cwd=self.root, **kw)

    def require(self):
        for name in ['.env', 'compose.yml', 'site-state/public-environment.json']:
            if not (self.root / name).is_file():
                raise ReleaseError(f'不是已初始化的公益实例：缺少 {name}；首次使用请运行 install')
        marker = json.loads((self.root / 'site-state/public-environment.json').read_text())
        if marker.get('purpose') != 'public-benefit':
            raise ReleaseError('拒绝操作非公益数据库')
        if not self.database.is_file():
            raise ReleaseError('公益数据库缺失，禁止自动新建覆盖现场')
        config = self.compose_config()
        self.project = config.get('name')
        if not self.project or not re.fullmatch('[a-z0-9][a-z0-9_-]+', self.project):
            raise ReleaseError('Compose project 身份无效')
        for service in COMPONENTS:
            custom = config['services'].get(service,{}).get('container_name')
            if custom and custom != f'{self.project}-{service}-1':
                raise ReleaseError('当前实例使用非标准容器名称，需要先核对专用发布配置')
        return config

    def compose(self):
        args = ['docker', 'compose']
        if self.project:
            args += ['--project-name', self.project]
        for name in self.files:
            args += ['-f', name]
        return args + ['--profile', 'cutover']

    def compose_config(self):
        return json.loads(self.command(self.compose() + ['config', '--format', 'json']).stdout)

    def container(self, service, missing=False):
        result = self.command(self.compose() + ['ps', '--all', '--quiet', service])
        ids = result.stdout.split()
        if not ids and missing:
            return None
        # Operators retain renamed old containers for recovery. They keep the
        # same Compose labels and appear in `ps --all`; never restart a backup.
        candidates = json.loads(self.command(['docker', 'inspect', *ids]).stdout) if ids else []
        current = [c for c in candidates if c.get('Name','').lstrip('/') == f'{self.project}-{service}-1']
        if not current and missing:
            return None
        if len(current) != 1:
            raise ReleaseError(f'{service} 当前容器不存在或不唯一；请核对安装状态')
        c = current[0]
        labels = c['Config'].get('Labels', {})
        if labels.get('com.docker.compose.project') != self.project or labels.get('com.docker.compose.service') != service:
            raise ReleaseError('容器 project/service 身份不匹配')
        return c

    def state(self):
        config = self.require()
        result = {'root': str(self.root), 'project': self.project, 'services': {}}
        for service in ('site', 'mirror', 'worker'):
            if service not in config['services']:
                continue
            c = self.container(service, missing=True)
            if not c:
                result['services'][service] = {'state': 'not-created'}
                continue
            desired = config['services'][service].get('image')
            result['services'][service] = {
                'state': c['State']['Status'], 'image': c['Image'],
                'revision': c['Config'].get('Labels', {}).get('org.opencontainers.image.revision'),
                'configured_image': desired, 'running_image_ref': c['Config']['Image'],
                'configuration_differs': desired != c['Config']['Image'],
            }
        result['admission'] = drain.change(self.database, 'status', 'status')
        return result

    def backup(self, label='manual'):
        directory = self.root / 'backups' / (time.strftime('%Y%m%d-%H%M%S', time.gmtime()) + '-' + label + '-' + secrets.token_hex(3))
        directory.mkdir(mode=0o700, parents=True)
        for name in ['.env', *self.files, *(['secrets.env'] if (self.root/'secrets.env').exists() else [])]:
            shutil.copyfile(self.root / name, directory / name)
            (directory / name).chmod(0o600)
        with closing(sqlite3.connect(f'{self.database.as_uri()}?mode=ro', uri=True)) as source:
            with closing(sqlite3.connect(directory / 'public.sqlite3')) as target:
                source.backup(target)
                if target.execute('pragma quick_check').fetchone()[0] != 'ok':
                    raise ReleaseError('备份完整性校验失败')
        (directory / 'public.sqlite3').chmod(0o600)
        atomic_json(directory / 'services.json', self.state())
        return str(directory)

    def plan(self, tag=None, services=None):
        self.require()
        tag = tag or self.github.latest()
        sha = self.github.resolve(tag)
        evidence = self.github.evidence(sha)
        selected, expected = [], {}
        for service in services or COMPONENTS:
            c = self.container(service)
            old = c['Config'].get('Labels', {}).get('org.opencontainers.image.revision', '')
            changed = self.github.changes(old, sha)
            if any(path.startswith(PATHS[service]) for path in changed):
                selected.append(service)
                expected[service] = c['Image']
        return {'tag': tag, 'sha': sha, 'services': selected, 'expected_images': expected,
                'evidence': evidence, 'worker': '保持原版本；账号运行器独立维护'}

    def source(self, sha):
        base = self.root / 'manager-cache'
        base.mkdir(mode=0o700, exist_ok=True)
        target = base / sha
        # Only this installed tool creates its source cache; failed/partial caches
        # have no completion receipt and are never accepted on a retry.
        receipt = base / (sha + '.json')
        if target.exists():
            saved = json.loads(receipt.read_text()) if receipt.is_file() else {}
            if saved.get('sha') != sha or saved.get('tree_sha256') != tree_digest(target):
                raise ReleaseError('源码缓存不完整；请保留现场后移走失败缓存，再重试')
            return target
        archive = base / (sha + '-' + secrets.token_hex(4) + '.tar.gz')
        self.github.download(sha, archive)
        extract_source(archive, target)
        atomic_json(receipt, {'sha': sha, 'archive_sha256': hashlib.sha256(archive.read_bytes()).hexdigest(),
                              'tree_sha256': tree_digest(target)})
        return target

    def build(self, sha, services):
        source = None
        for service in services:
            alias = f'chatshare-public-{service}:{sha}'
            found = self.command(['docker', 'image', 'inspect', alias], check=False)
            if found.returncode == 0:
                image = json.loads(found.stdout)[0]
                if image['Config'].get('Labels', {}).get('org.opencontainers.image.revision') != sha:
                    raise ReleaseError('同 SHA 镜像别名指向错误源码，拒绝覆盖')
                continue
            source = source or self.source(sha)
            folder = source / ('carpool' if service == 'site' else 'mirror-mvp')
            print(f'正在构建 {service}（{sha[:12]}）…', flush=True)
            self.command(['docker', 'build', '--build-arg', f'RELEASE_REVISION={sha}', '-f', folder / 'Dockerfile', '-t', alias, folder])
            image = json.loads(self.command(['docker', 'image', 'inspect', alias]).stdout)[0]
            if image['Config'].get('Labels', {}).get('org.opencontainers.image.revision') != sha:
                raise ReleaseError('构建镜像的源码标签不匹配')

    def health(self, services):
        # Container-local HTTP checks avoid Host-origin rewriting or touching user sessions.
        for service in services:
            c = self.container(service)
            script = ("import urllib.request,urllib.error; "
                      f"u='http://127.0.0.1:{8900 if service == 'site' else 8899}/'; "
                      "\ntry:\n r=urllib.request.urlopen(u,timeout=5); s=r.status\n"
                      "except urllib.error.HTTPError as e: s=e.code\n"
                      f"assert s in {([200] if service == 'site' else [401,403])},s")
            good = False
            for _ in range(12):
                if self.command(['docker', 'exec', c['Id'], 'python', '-c', script], timeout=10, check=False).returncode == 0:
                    good = True; break
                time.sleep(2)
            if not good:
                raise ReleaseError(f'{service} 启动检查失败；保留现场，请查看 status 并回滚')
        with closing(sqlite3.connect(f'{self.database.as_uri()}?mode=ro', uri=True)) as db:
            if db.execute('pragma quick_check').fetchone()[0] != 'ok' or db.execute('pragma foreign_key_check').fetchone():
                raise ReleaseError('数据库完整性检查失败')

    def update(self, plan, timeout=900):
        if not plan['services']:
            return {'state': 'already-current', 'tag': plan['tag']}
        self.build(plan['sha'], plan['services'])
        with lock(self.root / '.release.lock'):
            return self.promote(plan, timeout)

    def promote(self, plan, timeout):
        if self.github.resolve(plan['tag']) != plan['sha']:
            raise ReleaseError('发布 tag 在准备期间发生变化，拒绝更新')
        (self.root / 'releases').mkdir(mode=0o700, exist_ok=True)
        # Recheck CI immediately inside the guarded path; a local JSON file is not evidence.
        result = promote_guarded.promote(self.root, plan['tag'], plan['sha'], plan['services'],
            timeout=timeout, evidence_provider=self.github.evidence, project=self.project,
            compose_files=self.files, expected_images=plan['expected_images'], lock_held=True)
        self.health(plan['services'])
        if 'mirror' in plan['services']:
            drain.change(self.database, plan['tag'], 'resume')
        result['state'] = 'deployed-health-passed-browser-acceptance-required'
        atomic_json(self.root / 'releases' / plan['tag'] / 'result.json', result)
        return result

    def quiesce(self, owner, timeout):
        drain.change(self.database, owner, 'begin')
        deadline = time.monotonic() + timeout
        while drain.change(self.database, owner, 'status')['running_tasks']:
            if time.monotonic() >= deadline:
                drain.change(self.database, owner, 'resume')
                raise ReleaseError('等待运行任务结束超时；已恢复新准入，没有停止或重启服务')
            time.sleep(2)
        drain.change(self.database, owner, 'seal')

    def lifecycle(self, action, services, timeout):
        with lock(self.root / '.release.lock'):
            self.require()
            containers = {s: self.container(s) for s in services}
            owner = 'chatshare-manager-stop'
            if action in {'stop', 'restart'}:
                if 'mirror' in services:
                    self.quiesce(owner, timeout)
                # Stop only the exact existing containers; never compose down.
                self.command(['docker', 'stop', '--time', '60', *[c['Id'] for c in containers.values()]])
            if action in {'start', 'restart'}:
                for service in COMPONENTS:
                    if service in containers:
                        self.command(['docker', 'start', containers[service]['Id']])
                self.health(services)
                state = drain.change(self.database, owner, 'status')
                if state.get('gate') and state['gate']['owner'] == owner:
                    drain.change(self.database, owner, 'resume')
            return {'state': action + '-completed', 'services': services, 'data': 'preserved'}

    def rollback_plan(self, tag, services):
        if not TAG.fullmatch(tag):
            raise ReleaseError('回滚需要已部署版本号 v3.x.y（恢复该次部署之前的镜像）')
        release = self.root / 'releases' / tag
        prior = json.loads((release / 'prior-services.json').read_text())
        # An interrupted recreation may persist the new env while the old
        # container is still running. Accept only values recorded by this
        # release, and refuse rolling an unrelated newer deployment backwards.
        identity_file = release/'evidence.json'
        if not identity_file.exists(): identity_file = release/'result.json'
        target_sha = json.loads(identity_file.read_text()).get('sha','')
        if not SHA.fullmatch(target_sha):
            raise ReleaseError('发布记录缺少精确目标 SHA，请使用该历史版本的回滚工具')
        before_env = (release/'.env').read_text()
        current_env = (self.root/'.env').read_text()
        chosen = services or list(prior)
        if not chosen or set(chosen) - set(COMPONENTS) or set(chosen) - set(prior):
            raise ReleaseError('回滚组件与发布记录不匹配')
        expected = {}
        with closing(sqlite3.connect(f'{self.database.as_uri()}?mode=ro', uri=True)) as db:
            schema = db.execute('select max(version) from schema_migrations').fetchone()[0]
        for s in chosen:
            c = self.container(s)
            current_revision = c['Config']['Labels']['org.opencontainers.image.revision']
            if current_revision not in {target_sha,prior[s]['revision']}:
                raise ReleaseError('当前运行的是另一版本，不能撤回旧发布')
            key = 'PUBLIC_REVISION' if s == 'site' else 'PUBLIC_MIRROR_REVISION'
            current_selection = persistent_rollback.selected(current_env,key)
            if current_selection not in {target_sha,prior[s]['revision'],persistent_rollback.selected(before_env,key)}:
                raise ReleaseError('当前配置已被其他发布修改，拒绝回滚')
            expected[s] = current_selection
            image = json.loads(self.command(['docker', 'image', 'inspect', prior[s]['image']]).stdout)[0]
            labels = image['Config']['Labels']
            if (labels.get('org.opencontainers.image.revision') != prior[s]['revision'] or
                    not int(labels['chatshare.schema_min']) <= schema <= int(labels['chatshare.schema_max'])):
                raise ReleaseError('回滚镜像身份或 schema 兼容范围不匹配，拒绝降级')
        return {'release':tag, 'services':chosen, 'expected':expected, 'prior':{s:prior[s] for s in chosen}}

    def rollback(self, tag, services, timeout):
        with lock(self.root / '.release.lock'):
            plan = self.rollback_plan(tag, services)
            chosen = plan['services']
            gate = drain.change(self.database, tag, 'status')['gate']
            # A failed mirror update deliberately keeps its gate closed. Its own
            # rollback may recover that gate, but never another release's gate.
            owner = tag if gate and gate['owner'] == tag else 'rollback-' + tag
            if 'mirror' in chosen:
                self.quiesce(owner, timeout)
            self.backup('before-rollback')
            result = [persistent_rollback.apply(self.root, self.root/'releases'/tag, s, plan['expected'][s],
                        project=self.project, compose_files=self.files, lock_held=True) for s in chosen]
            self.health(chosen)
            if 'mirror' in chosen:
                drain.change(self.database, owner, 'resume')
            return {'state': 'rollback-health-passed-browser-acceptance-required', 'services': result}


def install_service(manager, args):
    root = manager.root
    if root.exists():
        raise ReleaseError('安装目标已存在；不覆盖数据。已有实例请用 status/start/update')
    for origin in [args.site_origin, args.mirror_origin]:
        validate_origin(origin or '')
    host = args.runner_host or ''
    if not re.fullmatch(r'[A-Za-z0-9.-]+(?::[0-9]+)?', host):
        raise ReleaseError('首次安装需要 --runner-host 域名（可含端口）')
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]+', args.project):
        raise ReleaseError('project 名称无效')
    if args.site_port == args.mirror_port or any(p < 1024 or p > 65535 for p in [args.site_port,args.mirror_port]):
        raise ReleaseError('两服务需要不同的非特权本机端口')
    existing = manager.runner(['docker','ps','--all','--quiet','--filter',f'label=com.docker.compose.project={args.project}'])
    if existing.stdout.strip():
        raise ReleaseError('该 Compose project 已有容器，拒绝接管；请选择独立 project')
    for port in [args.site_port, args.mirror_port]:
        with socket.socket() as probe:
            try: probe.bind(('127.0.0.1',port))
            except OSError: raise ReleaseError(f'本机端口 {port} 已占用，请指定独立端口') from None
    tag = args.tag or manager.github.latest()
    sha = manager.github.resolve(tag)
    evidence = manager.github.evidence(sha)
    output({'action': 'install', 'root': str(root), 'project': args.project, 'tag': tag, 'sha': sha,
            'services': list(COMPONENTS), 'network': 'loopback only', 'accounts': 'empty'})
    if args.dry_run:
        return
    confirm('创建新的空公益站实例？', args.yes)
    root.mkdir(parents=True, mode=0o700, exist_ok=False)
    with lock(root / '.manager.lock'):
        atomic_json(root / 'install-state.json', {'state': 'preparing', 'sha': sha, 'tag': tag})
        manager.build(sha, COMPONENTS)
        for d in ['site-state','mirror-state','releases']:
            (root / d).mkdir(mode=0o700)
        shared_key = secrets.token_urlsafe(48)
        fd = os.open(root / 'secrets.env', os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
        with os.fdopen(fd,'w') as f:
            f.write(f'CARPOOL_ENTRY_KEY={shared_key}\nMIRROR_CARPOOL_KEY={shared_key}\n')
        (root / '.env').write_text(f'PUBLIC_REVISION={sha}\nPUBLIC_MIRROR_REVISION={sha}\n')
        (root / '.env').chmod(0o600)
        template = json.loads((HERE / 'compose.template.json').read_text())
        template['name'] = args.project
        site, mirror = template['services']['site'], template['services']['mirror']
        site['environment'].update(CARPOOL_ORIGIN=args.site_origin, CARPOOL_MIRROR_ORIGIN=args.mirror_origin)
        mirror['environment'].update(MIRROR_PUBLIC_ORIGIN=args.mirror_origin, MIRROR_CARPOOL_PUBLIC=args.site_origin, MIRROR_RUNNER_PUBLIC=host)
        site['ports'] = [f'127.0.0.1:{args.site_port}:8900']
        mirror['ports'] = [f'127.0.0.1:{args.mirror_port}:8899']
        atomic_json(root / 'compose.yml', template)  # JSON is valid YAML; no parser dependency.
        manager.project = args.project
        manager.command(['docker','run','--rm','--network','none','-v',str(root/'site-state')+':/state',
            f'chatshare-public-site:{sha}','python','-m','carpool.public_environment','--state-root','/state',
            '--public-origin',args.site_origin,'--mirror-origin',args.mirror_origin])
        manager.require()
        manager.command(manager.compose()+['up','-d','--no-build','--pull','never','site','mirror'])
        manager.health(COMPONENTS)
        receipt = {'state':'installed-loopback-only','tag':tag,'sha':sha,'evidence':evidence,
                   'next':'配置反向代理/TLS；管理员通过 grant_admin 交互设置；账号和运行器独立接入'}
        atomic_json(root/'install-state.json',receipt)
        output(receipt)


def login(path):
    path = Path(path)
    token = getpass.getpass('GitHub 只读令牌（本仓库 Contents/Actions Read，输入不回显）：').strip()
    if not token or any(c.isspace() for c in token):
        raise ReleaseError('令牌为空或包含空白')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.candidate-' + secrets.token_hex(4))
    fd = os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    try:
        with os.fdopen(fd,'w') as f:f.write(token+'\n')
        api = GitHub(temp)
        repo = api.api('')
        if repo.get('full_name') != 'hotsu32/chat-mirror':
            raise ReleaseError('仓库身份不匹配')
        api.api('actions/workflows/public-benefit-tests.yml')
        temp.replace(path)
    finally:
        if temp.exists():temp.unlink()
    print('只读仓库访问已验证并保存；令牌不会传给应用容器。')


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',default=DEFAULT_ROOT,help='实例目录')
    p.add_argument('--token-file',default=DEFAULT_TOKEN,help='0600 GitHub 只读令牌文件')
    sub = p.add_subparsers(dest='action')
    for name in ['status','check','update','install','start','stop','restart','backup','rollback','login']:
        q = sub.add_parser(name)
        if name in ['check','update','install']:
            q.add_argument('--tag',help='v3.x.y；默认最新公益正式 tag')
        if name in ['check','update','start','stop','restart','rollback']:
            q.add_argument('--services',nargs='+',choices=COMPONENTS)
        if name in ['update','install','start','stop','restart','backup','rollback']:
            q.add_argument('--yes',action='store_true')
            q.add_argument('--dry-run',action='store_true')
        if name in ['update','stop','restart','rollback']:
            q.add_argument('--timeout',type=int,default=900,choices=range(0,1801),metavar='0..1800')
        if name == 'rollback':q.add_argument('--release',required=True,help='恢复该次发布之前的版本')
        if name == 'install':
            q.add_argument('--site-origin',required=True)
            q.add_argument('--mirror-origin',required=True)
            q.add_argument('--runner-host',required=True)
            q.add_argument('--project',default='chatshare-public-production')
            q.add_argument('--site-port',type=int,default=60432)
            q.add_argument('--mirror-port',type=int,default=60431)
    return p


def menu(args):
    print('\nChatShare 公益服务管理\n1. 查看状态\n2. 检查更新\n3. 自动更新\n4. 启动\n5. 停止\n6. 重启\n7. 备份\n8. 回滚\n9. 安装新实例\n10. 配置 GitHub 访问\n0. 退出')
    choice = input('请选择：').strip()
    actions = {'1':'status','2':'check','3':'update','4':'start','5':'stop','6':'restart','7':'backup','8':'rollback','9':'install','10':'login'}
    if choice == '0':return None
    if choice not in actions:raise ReleaseError('无效选择')
    argv = ['--root',str(args.root),'--token-file',str(args.token_file),actions[choice]]
    if choice == '8':argv += ['--release',input('要撤回的发布版本（v3.x.y）：').strip()]
    if choice == '9':
        argv[1] = input('新实例绝对目录（必须尚不存在）：').strip()
        for flag, prompt in [('--site-origin','站点 HTTPS origin：'),('--mirror-origin','镜像 HTTPS origin：'),('--runner-host','Runner 域名：')]:
            argv += [flag,input(prompt).strip()]
        for flag, prompt in [('--project','独立实例名称：'),('--site-port','站点本机端口（1024–65535）：'),('--mirror-port','镜像本机端口（1024–65535）：')]:
            argv += [flag,input(prompt).strip()]
    return parser().parse_args(argv)


def main(argv=None):
    args = parser().parse_args(argv)
    if not args.action:
        if not sys.stdin.isatty():
            parser().print_help(); return 0
        args = menu(args)
        if args is None:return 0
    if os.geteuid() != 0:
        raise ReleaseError('需要管理员权限，请运行 sudo chatshare-update')
    if args.action == 'login':
        login(args.token_file);return 0
    manager = Manager(args.root,args.token_file)
    if args.action == 'install':
        install_service(manager,args);return 0
    manager.require()
    if args.action == 'status':
        output(manager.state());return 0
    if args.action == 'check':
        output(manager.plan(args.tag,args.services));return 0
    # One manager at a time, including potentially slow builds. Legacy deploys
    # share the inner .release.lock and are additionally fenced by expected IDs.
    with lock(manager.root/'.manager.lock'):
        if args.action == 'update':
            plan = manager.plan(args.tag,args.services);output(plan)
            if not plan['services'] or args.dry_run:return 0
            confirm('备份后更新上述组件？',args.yes)
            output(manager.update(plan,args.timeout))
        else:
            services = getattr(args,'services',None)
            plan = manager.rollback_plan(args.release,services) if args.action == 'rollback' else {
                'services': services or list(COMPONENTS), 'data':'preserved'}
            output({'action':args.action,'root':str(manager.root),**plan})
            if args.dry_run:return 0
            confirm('执行上述操作？',args.yes)
            if args.action == 'backup':
                with lock(manager.root / '.release.lock'):output({'backup':manager.backup()})
            elif args.action == 'rollback':output(manager.rollback(args.release,services,args.timeout))
            else:output(manager.lifecycle(args.action,services or list(COMPONENTS),getattr(args,'timeout',900)))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (RuntimeError,ValueError,OSError,KeyError,sqlite3.Error) as exc:
        # Only ReleaseError is explicitly sanitized; never expose raw config/JSON/IO errors.
        print('失败：' + (str(exc) if isinstance(exc,ReleaseError) else f'检查失败（{type(exc).__name__}）；保留现场，请核对状态和版本记录'),file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print('操作已中断，请用 status 核对状态；写操作的备份与排空标记保留。',file=sys.stderr)
        raise SystemExit(130)
