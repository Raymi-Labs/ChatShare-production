"""Read authoritative release/CI facts over authenticated GitHub HTTPS.

This is online verification, not a synthetic replacement for an offline signature.
The repository and workflow are fixed in installed code; credentials never enter
subprocess argv, receipts, errors, source archives or production application env.
"""
import json
import os
import re
import ssl
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = 'hotsu32/chat-mirror'
WORKFLOW = '.github/workflows/public-benefit-tests.yml'
TAG = re.compile(r'v3\.(\d+)\.(\d+)\Z')
SHA = re.compile(r'[0-9a-f]{40}\Z')


class ReleaseError(RuntimeError):
    pass


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urllib.parse.urlsplit(newurl)
        if url.scheme != 'https' or url.hostname not in {'api.github.com', 'codeload.github.com'}:
            raise ReleaseError('拒绝不受信的 GitHub 下载跳转')
        result = super().redirect_request(req, fp, code, msg, headers, newurl)
        if url.hostname != urllib.parse.urlsplit(req.full_url).hostname:
            result.remove_header('Authorization')
        return result


class GitHub:
    def __init__(self, token_file=None):
        self.token_file = Path(token_file) if token_file else None
        self.opener = urllib.request.build_opener(
            SafeRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context()))

    def token(self):
        if not self.token_file or not self.token_file.is_file():
            raise ReleaseError('私有仓库尚未登录，请先运行 chatshare-update login')
        stat = self.token_file.stat()
        if self.token_file.is_symlink() or stat.st_mode & 0o077 or stat.st_uid != os.geteuid():
            raise ReleaseError('GitHub 凭据文件必须由当前管理员拥有，权限为 0600')
        token = self.token_file.read_text().strip()
        if not token or any(c.isspace() for c in token):
            raise ReleaseError('GitHub 凭据文件格式错误')
        return token

    def open(self, path):
        request = urllib.request.Request('https://api.github.com/repos/' + REPO + '/' + path,
            headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'chatshare-update',
                     'Authorization': 'Bearer ' + self.token(), 'X-GitHub-Api-Version': '2022-11-28'})
        try:
            return self.opener.open(request, timeout=30)
        except urllib.error.HTTPError as exc:
            raise ReleaseError(f'GitHub 请求失败（HTTP {exc.code}）；请检查 Contents/Actions 只读权限及额度') from None
        except (OSError, urllib.error.URLError):
            raise ReleaseError('GitHub 网络请求失败；未跳过版本或 CI 检查') from None

    def api(self, path):
        with self.open(path) as response:
            payload = response.read(8 * 1024 * 1024 + 1)
        if len(payload) > 8 * 1024 * 1024:
            raise ReleaseError('GitHub 响应超出允许大小')
        try:
            return json.loads(payload)
        except ValueError:
            raise ReleaseError('GitHub 响应格式错误') from None

    def latest(self):
        # Stable application tags; tools, commercial and prereleases are excluded.
        candidates = self.api('git/matching-refs/tags/v3.')
        tags = [r['ref'].removeprefix('refs/tags/') for r in candidates]
        tags = [t for t in tags if TAG.fullmatch(t)]
        if not tags:
            raise ReleaseError('未找到已发布的公益应用版本 v3.x.y')
        return max(tags, key=lambda t: tuple(map(int, TAG.fullmatch(t).groups())))

    def resolve(self, tag):
        if not TAG.fullmatch(tag):
            raise ReleaseError('仅接受公益正式应用 tag：v3.x.y')
        obj = self.api('git/ref/tags/' + tag)['object']
        for _ in range(5):
            if obj['type'] == 'commit' and SHA.fullmatch(obj['sha']):
                return obj['sha']
            if obj['type'] != 'tag' or not SHA.fullmatch(obj['sha']):
                break
            obj = self.api('git/tags/' + obj['sha'])['object']
        raise ReleaseError('版本 tag 未解析到唯一的完整提交 SHA')

    def evidence(self, sha):
        if not SHA.fullmatch(sha):
            raise ReleaseError('提交 SHA 无效')
        runs = self.api('actions/workflows/public-benefit-tests.yml/runs?' +
                        urllib.parse.urlencode({'head_sha': sha, 'status': 'completed', 'per_page': 100}))
        for candidate in runs.get('workflow_runs', []):
            if candidate.get('head_sha') != sha or candidate.get('conclusion') != 'success':
                continue
            run_id = candidate['id']
            run = self.api(f'actions/runs/{run_id}')
            attempt = run['run_attempt']
            jobs = self.api(f'actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100')
            return validate_ci(run, jobs, sha)
        raise ReleaseError('此精确提交没有通过完整公益 CI，拒绝更新')

    def changes(self, before, after):
        if not SHA.fullmatch(before) or not SHA.fullmatch(after):
            raise ReleaseError('运行镜像缺少可信的完整 SHA')
        if before == after:
            return []
        result = self.api(f'compare/{before}...{after}')
        if result.get('status') != 'ahead' or result.get('merge_base_commit', {}).get('sha') != before:
            raise ReleaseError('目标不是当前版本的后续提交；降级请使用 rollback')
        files = result.get('files', [])
        if len(files) >= 300:
            raise ReleaseError('版本跨度过大，无法完整核对变更文件，请分阶段更新')
        return [name for f in files for name in [f['filename'], f.get('previous_filename', f['filename'])]]

    def download(self, sha, target):
        if not SHA.fullmatch(sha):
            raise ReleaseError('下载 SHA 无效')
        target = Path(target)
        with self.open('tarball/' + sha) as response, target.open('xb') as output:
            os.chmod(target, 0o600)
            total = 0
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                total += len(block)
                if total > 256 * 1024 * 1024:
                    raise ReleaseError('源码压缩包超过 256 MiB')
                output.write(block)


def validate_ci(run, jobs, sha):
    if (run.get('head_sha') != sha or run.get('status') != 'completed' or
        run.get('conclusion') != 'success' or run.get('path') != WORKFLOW or
        run.get('repository', {}).get('full_name') != REPO or
        run.get('head_repository', {}).get('full_name') != REPO or
        run.get('event') not in {'push', 'workflow_dispatch'}):
        raise ReleaseError('CI 来源或提交身份不匹配')
    items = jobs.get('jobs', [])
    if jobs.get('total_count') != len(items):
        raise ReleaseError('CI job 证据不完整')
    for name, steps in {
        'test-carpool': ['Full component suite', 'Retain JUnit evidence in logs'],
        'test-mirror-mvp': ['Full component suite', 'Retain JUnit evidence in logs'],
        'dependency-audit': ['Audit locked runtime packages'],
    }.items():
        found = [j for j in items if j.get('name') == name]
        if len(found) != 1 or found[0].get('conclusion') != 'success':
            raise ReleaseError('完整测试或依赖审计未通过')
        for step in steps:
            found_steps = [s for s in found[0].get('steps', []) if s.get('name') == step]
            if len(found_steps) != 1 or found_steps[0].get('conclusion') != 'success':
                raise ReleaseError('完整测试步骤失败或被跳过')
    return {'version': 1, 'verification': 'github-live-https', 'repository': REPO,
            'sha': sha, 'workflow': WORKFLOW, 'run_id': run['id'],
            'run_attempt': run['run_attempt'], 'result': 'passed',
            'url': f'https://github.com/{REPO}/actions/runs/{run["id"]}'}


def extract_source(archive, destination):
    """Extract regular files only, stripping exactly one GitHub archive prefix."""
    destination = Path(destination)
    if destination.exists():
        raise ReleaseError('源码目标已存在，不覆盖已有目录')
    with tarfile.open(archive, 'r:gz') as bundle:
        members = bundle.getmembers()
        total = 0
        prefix = None
        planned = []
        seen = set()
        for member in members:
            parts = Path(member.name).parts
            if not parts or Path(member.name).is_absolute() or '..' in parts:
                raise ReleaseError('源码包含不安全路径')
            prefix = prefix or parts[0]
            if parts[0] != prefix or member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                raise ReleaseError('源码包含不允许的链接或特殊文件')
            if len(parts) == 1:
                if not member.isdir():
                    raise ReleaseError('源码包顶层必须是目录')
                continue
            relative = Path(*parts[1:])
            if str(relative) in seen:
                raise ReleaseError('源码包包含重复路径')
            seen.add(str(relative))
            total += member.size
            if total > 1024 * 1024 * 1024 or len(seen) > 100000:
                raise ReleaseError('源码包展开大小超限')
            planned.append((member, relative))
        destination.mkdir(mode=0o700, parents=True)
        for member, relative in planned:
            path = destination / relative
            if member.isdir():
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(member) as source, path.open('xb') as output:
                    while block := source.read(1024 * 1024):
                        output.write(block)
                path.chmod(0o755 if member.mode & 0o111 else 0o644)
