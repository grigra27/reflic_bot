"""Operator for an explicitly requested project relocation through the CI SSH channel.

The optional CI input supplies the legacy name. Normal deployments never call it.
Recovery archives and application credentials remain private on the server.
"""
from pathlib import Path
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time

OLD = globals().get('OLD', '')
NEW = 'reflic_bot'
OLD_DIR = Path('/opt') / OLD
NEW_DIR = Path('/opt') / NEW
OLD_CONTAINER = OLD
BACKUPS = Path('/var/backups/reflic_bot')
RUN = BACKUPS / 'project-rename-20261112'
PLAN = RUN / 'plan.json'


def emit(event, **values):
    print(json.dumps({'event': event, **values}), flush=True)


def run(*args):
    result = subprocess.run(args, text=True, capture_output=True)
    if result.returncode:
        # Error strings might contain credentials. Keep complete diagnostics private.
        if RUN.is_dir():
            p = RUN / 'last-command-error.log'
            p.write_text(result.stderr)
            os.chmod(p, 0o600)
        raise RuntimeError('Command failed: ' + ' '.join(args[:3]) + '; exit ' + str(result.returncode))
    return result.stdout.strip()


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + '\n')
    os.chmod(path, 0o600)


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        while data := stream.read(1024 * 1024):
            value.update(data)
    return value.hexdigest()


def manifest(root):
    result = {}
    for p in sorted(root.rglob('*')):
        if p.is_symlink():
            raise RuntimeError('Unexpected symlink in persistent data')
        if p.is_file():
            result[str(p.relative_to(root))] = {'size': p.stat().st_size, 'sha256': digest(p)}
    return result


def db_summary(path):
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
    try:
        check = db.execute('PRAGMA quick_check').fetchone()[0]
        if check != 'ok':
            raise RuntimeError('SQLite quick_check failed')
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {'quick_check': check, 'table_counts': {t: db.execute('SELECT COUNT(*) FROM "' + t.replace('"', '""') + '"').fetchone()[0] for t in tables}}
    finally:
        db.close()


def container(name):
    return json.loads(run('docker', 'inspect', name))[0]


def all_containers():
    ids = run('docker', 'ps', '-aq').splitlines()
    return json.loads(run('docker', 'inspect', *ids)) if ids else []


def app_hashes(root):
    files = run('git', '-C', str(root), 'ls-files', 'app').splitlines()
    return {p: digest(root / p) for p in files}


def neighbors():
    return {d['Name'].lstrip('/'): {'id': d['Id'], 'running': d['State']['Running']} for d in all_containers() if d['Name'].lstrip('/') not in (OLD_CONTAINER, NEW)}


def check_archive(path, expected, prefix=''):
    seen = {}
    with tarfile.open(path, 'r:gz') as archive:
        for entry in archive.getmembers():
            if entry.isfile():
                name = entry.name.removeprefix(prefix).removeprefix('./')
                if name in expected:
                    stream = archive.extractfile(entry)
                    value = hashlib.sha256()
                    while data := stream.read(1024 * 1024):
                        value.update(data)
                    seen[name] = {'size': entry.size, 'sha256': value.hexdigest()}
    if seen != expected:
        raise RuntimeError('Backup archive verification failed')


def check_image_archive(path, image_id):
    with tarfile.open(path, 'r:gz') as archive:
        saved = json.load(archive.extractfile('manifest.json'))
        try:
            index = json.load(archive.extractfile('index.json'))
        except KeyError:
            config = archive.extractfile(saved[0]['Config']).read()
            if 'sha256:' + hashlib.sha256(config).hexdigest() != image_id:
                raise RuntimeError('Legacy recovery image identity mismatch')
            return
        roots = [d for d in index['manifests'] if d['digest'] == image_id]
        if len(roots) != 1:
            raise RuntimeError('OCI recovery image root identity mismatch')
        verified = set()
        def check(descriptor):
            value = descriptor['digest']
            if value in verified:
                return
            algorithm, digest_value = value.split(':', 1)
            if algorithm != 'sha256' or len(digest_value) != 64:
                raise RuntimeError('Unsupported OCI descriptor digest')
            member = 'blobs/sha256/' + digest_value
            stream = archive.extractfile(member)
            h = hashlib.sha256()
            length = 0
            chunks = [] if ('manifest' in descriptor['mediaType'] or 'index' in descriptor['mediaType']) else None
            while block := stream.read(1024 * 1024):
                h.update(block)
                length += len(block)
                if chunks is not None:
                    chunks.append(block)
            if h.hexdigest() != digest_value or length != descriptor['size']:
                raise RuntimeError('OCI recovery image blob mismatch')
            verified.add(value)
            if chunks is not None:
                document = json.loads(b''.join(chunks))
                children = document.get('manifests', []) + document.get('layers', [])
                if document.get('config'):
                    children.append(document['config'])
                for child in children:
                    check(child)
        check(roots[0])
        config_digest = 'sha256:' + saved[0]['Config'].split('/')[-1]
        if config_digest not in verified:
            raise RuntimeError('Saved runtime config is outside the verified OCI graph')



RECOVERY_IMAGE = "reflic_bot:before-rename-20261112"
ASSETS = globals().get('ASSETS')


def runtime_identity(name):
    code = """import asyncio,hashlib,importlib.metadata,json,os
from pathlib import Path
from aiogram import Bot
async def main():
    bot=Bot(os.environ['TELEGRAM_BOT_TOKEN'])
    try:
        me=await bot.get_me()
        commands=await bot.get_my_commands()
        print(json.dumps({'username':me.username,'commands':[c.command for c in commands],
            'packages':{d.metadata['Name']:d.version for d in importlib.metadata.distributions()},
            'app_hashes':{str(p.relative_to('/app')):hashlib.sha256(p.read_bytes()).hexdigest() for p in Path('/app/app').rglob('*.py')}}))
    finally:
        await bot.session.close()
asyncio.run(main())
"""
    return json.loads(run('docker', 'exec', name, 'python', '-c', code))


def compose(*args):
    return run('docker', 'compose', '--project-directory', str(NEW_DIR), '--env-file', str(NEW_DIR / 'deploy.env'), '-f', str(NEW_DIR / 'docker-compose.prod.yml'), *args)


def verify_config(plan):
    new = container(NEW)
    labels = new['Config'].get('Labels') or {}
    if not new['State']['Running'] or new.get('RestartCount') != 0:
        raise RuntimeError('Target bot is not stable')
    if labels.get('com.docker.compose.project') != NEW or labels.get('com.docker.compose.project.working_dir') != str(NEW_DIR):
        raise RuntimeError('Unexpected Compose project binding')
    mount = next(m for m in new['Mounts'] if m['Destination'] == '/app/data')
    if mount['Type'] != 'bind' or mount['Source'] != str(NEW_DIR / 'data'):
        raise RuntimeError('Unexpected SQLite data mount')
    if digest(NEW_DIR / '.env') != plan['env_sha256']:
        raise RuntimeError('Application configuration changed')
    state = db_summary(NEW_DIR / 'data/reflection.db')
    for table, count in plan['cold_state']['table_counts'].items():
        if state['table_counts'].get(table, -1) < count:
            raise RuntimeError('Persistent rows were lost: ' + table)
    if neighbors() != plan['neighbors']:
        raise RuntimeError('Unrelated containers changed identity or state')
    if OLD_DIR.exists() or (Path('/var/backups') / OLD).exists():
        raise RuntimeError('Legacy server path remains')
    if any(d['Name'].lstrip('/') == OLD_CONTAINER and d['State']['Running'] for d in all_containers()):
        raise RuntimeError('Legacy bot is still running')
    return new, state


def prepare():
    if PLAN.exists() and json.loads(PLAN.read_text())['phase'] != 'preparing':
        emit('already_prepared', phase=json.loads(PLAN.read_text())['phase'])
        return
    if not OLD_DIR.is_dir() or NEW_DIR.exists():
        raise RuntimeError('Unexpected server directory state')
    old = container(OLD_CONTAINER)
    if not old['State']['Running'] or old.get('RestartCount') != 0:
        raise RuntimeError('Original bot is not healthy')
    mount = next(m for m in old['Mounts'] if m['Destination'] == '/app/data')
    if mount['Source'] != str(OLD_DIR / 'data') or mount['Type'] != 'bind':
        raise RuntimeError('Unexpected source storage')
    if any(d['Name'].lstrip('/') == NEW for d in all_containers()):
        raise RuntimeError('New container name is already occupied')
    if shutil.disk_usage('/opt').free < 1024 ** 3:
        raise RuntimeError('Not enough space for recovery backup')
    old_backups = (Path('/var/backups') / OLD)
    if old_backups.exists():
        if BACKUPS.exists():
            raise RuntimeError('Both backup roots exist')
        old_backups.rename(BACKUPS)
    BACKUPS.mkdir(mode=0o700, exist_ok=True)
    RUN.mkdir(mode=0o700, exist_ok=True)
    os.chmod(RUN, 0o700)
    identity = runtime_identity(OLD_CONTAINER)
    if identity['username'] != NEW:
        raise RuntimeError('Telegram bot username differs from requested name')
    for path, value in ASSETS['app_hashes'].items():
        if path not in ('app/main.py', 'app/database/models.py') and identity['app_hashes'].get(path) != value:
            raise RuntimeError('Unexpected application divergence: ' + path)
    save(RUN / 'old-container.json', old)
    plan = {'phase':'preparing','image_id':old['Image'],'old_image_tag':old['Config']['Image'],
            'old_container_id':old['Id'],'neighbors':neighbors(),'env_sha256':digest(OLD_DIR / '.env'),
            'runtime_before':identity,'data_inode':(OLD_DIR / 'data').stat().st_ino,
            'data_owner':(OLD_DIR / 'data').stat().st_uid,
            'prepared_at':datetime.now(timezone.utc).isoformat()}
    save(PLAN, plan)
    save(RUN / 'assets.json', ASSETS)
    for name in ('deploy.env','docker-compose.prod.yml','deploy_remote.sh'):
        shutil.copy2(OLD_DIR / name, RUN / ('before-' + name))
        os.chmod(RUN / ('before-' + name), 0o600)
    with sqlite3.connect(OLD_DIR / 'data/reflection.db') as source, sqlite3.connect(RUN / 'database-online.db') as target:
        source.backup(target)
    os.chmod(RUN / 'database-online.db', 0o600)
    db_summary(RUN / 'database-online.db')
    with tarfile.open(RUN / 'configuration-before.tar.gz','w:gz') as archive:
        archive.add(OLD_DIR,arcname='project',filter=lambda entry: None if entry.name == 'project/data' else entry)
    os.chmod(RUN / 'configuration-before.tar.gz',0o600)
    run('docker','image','tag',old['Image'],RECOVERY_IMAGE)
    emit('saving_recovery_image')
    with gzip.open(RUN / 'image-before.tar.gz','wb',compresslevel=3) as output:
        process=subprocess.Popen(['docker','image','save',old['Image']],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        shutil.copyfileobj(process.stdout,output,1024*1024)
        process.stdout.close()
        error=process.stderr.read()
        if process.wait():raise RuntimeError('Recovery image export failed')
    os.chmod(RUN / 'image-before.tar.gz',0o600)
    check_image_archive(RUN / 'image-before.tar.gz',old['Image'])
    plan['phase']='prepared';save(PLAN,plan)
    emit('prepared',backup=str(RUN),image_identity_verified=True,state=db_summary(OLD_DIR/'data/reflection.db'))


def rollback_runtime():
    plan=json.loads(PLAN.read_text())
    present={d['Name'].lstrip('/'):d for d in all_containers()}
    if NEW in present:
        if present[NEW]['Config'].get('Labels',{}).get('com.docker.compose.project') != NEW:
            raise RuntimeError('Target container is owned by another project')
        run('docker','update','--restart=no',NEW)
        run('docker','stop','--time','30',NEW)
    if NEW_DIR.exists() and not OLD_DIR.exists():NEW_DIR.rename(OLD_DIR)
    for name in ('deploy.env','docker-compose.prod.yml','deploy_remote.sh'):
        target=OLD_DIR/name
        previous=target.stat()
        target.write_bytes((RUN/('before-'+name)).read_bytes())
        os.chown(target,previous.st_uid,previous.st_gid)
        os.chmod(target,previous.st_mode & 0o777)
    old=container(OLD_CONTAINER)
    if old['Id'] != plan['old_container_id']:raise RuntimeError('Original container identity changed')
    run('docker','update','--restart=unless-stopped',OLD_CONTAINER)
    run('docker','start',OLD_CONTAINER)
    plan['phase']='rolled_back';save(PLAN,plan)
    emit('original_runtime_restored')


def cutover():
    plan=json.loads(PLAN.read_text())
    if plan['phase'] != 'prepared':raise RuntimeError('Migration is not prepared')
    old=container(OLD_CONTAINER)
    if old['Id'] != plan['old_container_id'] or old['Image'] != plan['image_id'] or not old['State']['Running']:
        raise RuntimeError('Original runtime changed')
    if NEW_DIR.exists():raise RuntimeError('Target directory is occupied')
    plan['phase']='stopping';save(PLAN,plan)
    run('docker','update','--restart=no',OLD_CONTAINER)
    run('docker','stop','--time','30',OLD_CONTAINER)
    plan['phase']='stopped';save(PLAN,plan)
    source=OLD_DIR/'data'
    plan['data_manifest']=manifest(source);plan['cold_state']=db_summary(source/'reflection.db')
    with tarfile.open(RUN/'project-cold-before.tar.gz','w:gz') as archive:
        archive.add(OLD_DIR,arcname='project')
    os.chmod(RUN/'project-cold-before.tar.gz',0o600)
    check_archive(RUN/'project-cold-before.tar.gz',plan['data_manifest'],'project/data/')
    save(PLAN,plan)
    OLD_DIR.rename(NEW_DIR)
    if manifest(NEW_DIR/'data') != plan['data_manifest'] or (NEW_DIR/'data').stat().st_ino != plan['data_inode']:
        raise RuntimeError('Data directory identity changed')
    assets=json.loads((RUN/'assets.json').read_text())
    (NEW_DIR/'docker-compose.prod.yml').write_text(assets['compose'])
    (NEW_DIR/'deploy_remote.sh').write_text(assets['script'])
    (NEW_DIR/'deploy.env').write_text('IMAGE_REF='+RECOVERY_IMAGE+'\n')
    config=json.loads(compose('config','--format','json'))
    if config['name'] != NEW or config['services']['bot']['container_name'] != NEW:
        raise RuntimeError('New Compose identity mismatch')
    compose('up','-d','--no-build','--pull','never')
    plan['phase']='migrated';plan['cold_move_verified']=True;save(PLAN,plan)
    new,state=verify_config(plan)
    if new['Image'] != plan['image_id']:raise RuntimeError('Initial runtime image changed')
    emit('cutover_verified',container=NEW,state=state,data_inode_preserved=True,original_image_preserved=True)


def verify(commit):
    if len(commit)!=40 or any(c not in '0123456789abcdef' for c in commit):raise RuntimeError('Invalid commit')
    plan=json.loads(PLAN.read_text());new,state=verify_config(plan)
    image=json.loads(run('docker','image','inspect',new['Image']))[0]
    labels=image['Config'].get('Labels') or {}
    expected={'org.opencontainers.image.source':'https://github.com/grigra27/reflic_bot',
              'org.opencontainers.image.url':'https://github.com/grigra27/reflic_bot',
              'org.opencontainers.image.title':NEW,'org.opencontainers.image.revision':commit}
    if any(labels.get(k)!=v for k,v in expected.items()):raise RuntimeError('Published image identity mismatch')
    identity=runtime_identity(NEW)
    if identity['username'] != NEW or set(identity['commands']) != set(plan['runtime_before']['commands']):
        raise RuntimeError('Telegram identity or command menu changed')
    assets=json.loads((RUN/'assets.json').read_text())
    if identity['app_hashes'] != assets['app_hashes']:raise RuntimeError('Published application differs from reviewed source')
    def normalize(name):return name.lower().replace('_','-').replace('.','-')
    before={normalize(k):v for k,v in plan['runtime_before']['packages'].items() if normalize(k)!=OLD}
    after={normalize(k):v for k,v in identity['packages'].items() if normalize(k)!=NEW.replace('_','-')}
    if before != after:raise RuntimeError('Installed runtime dependency versions changed')
    if not any(normalize(k)==NEW.replace('_','-') for k in identity['packages']):raise RuntimeError('Renamed distribution is missing')
    raw=subprocess.run(['docker','logs','--tail','150',NEW],capture_output=True,text=True)
    logs=raw.stdout+raw.stderr
    if 'reflic_bot started' not in logs:raise RuntimeError('Application startup was not observed')
    if plan['phase']!='complete':plan['phase']='verified'
    summary={'container':NEW,'container_id':new['Id'],'running':True,'restart_count':new.get('RestartCount'),
             'image':new['Config']['Image'],'image_id':new['Image'],'commit':commit,
             'state':state,'telegram':{'username':identity['username'],'commands':identity['commands']},
             'dependencies_preserved':len(before),'source_hashes_verified':True,'other_containers_preserved':True}
    plan['runtime_verification']=summary;save(PLAN,plan);emit('verified',**summary)


def cleanup(commit):
    verify(commit)
    plan=json.loads(PLAN.read_text())
    if plan['phase']=='complete':
        emit('already_complete', backup=str(RUN))
        return
    if plan['phase']!='verified':raise RuntimeError('Migration is not ready for cleanup')
    old=container(OLD_CONTAINER)
    if old['Id']!=plan['old_container_id'] or old['State']['Running']:raise RuntimeError('Unexpected legacy runtime')
    check_archive(RUN/'project-cold-before.tar.gz',plan['data_manifest'],'project/data/')
    run('docker','rm',OLD_CONTAINER)
    network=json.loads(run('docker','network','inspect',OLD+'_default'))[0]
    if network.get('Containers'):raise RuntimeError('Legacy network still has endpoints')
    run('docker','network','rm',OLD+'_default')
    tags=run('docker','image','ls','ghcr.io/grigra27/' + OLD,'--format','{{.Repository}}:{{.Tag}}').splitlines()
    for tag in tags:
        if tag.startswith('ghcr.io/grigra27/' + OLD + ':') and not tag.endswith(':<none>'):
            run('docker','image','rm',tag)
    plan['phase']='complete';save(PLAN,plan)
    emit('completed',backup=str(RUN),old_path_absent=not OLD_DIR.exists(),new_path=str(NEW_DIR),legacy_image_tags_removed=len(tags))




def validate_legacy_name(name):
    import re
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name) or name == NEW:
        raise ValueError('Invalid legacy project name')
    return name


def ensure_migrated():
    if NEW_DIR.exists():
        if OLD_DIR.exists() or not PLAN.exists():
            raise RuntimeError('Ambiguous project directories or missing migration record')
        phase=json.loads(PLAN.read_text())['phase']
        if phase not in ('migrated','verified','complete'):
            raise RuntimeError('Existing target is not a verified migration result')
        emit('already_migrated', phase=phase)
        return
    prepare()
    cutover()


def render_operator(legacy):
    validate_legacy_name(legacy)
    import hashlib
    root=Path(__file__).resolve().parents[1]
    assets={'compose':(root/'deploy/docker-compose.prod.yml').read_text(),
            'script':(root/'deploy/deploy_remote.sh').read_text(),
            'app_hashes':{str(p.relative_to(root)):hashlib.sha256(p.read_bytes()).hexdigest() for p in (root/'app').rglob('*.py')}}
    return 'OLD = '+repr(legacy)+'\nASSETS = '+repr(assets)+'\n'+Path(__file__).read_text()


if __name__=='__main__':
    action=sys.argv[1]
    if action=='render':
        print(render_operator(sys.argv[2]))
        raise SystemExit(0)
    validate_legacy_name(OLD)
    if not ASSETS:
        raise SystemExit('Render the operator from the reviewed repository first')
    if action=='migrate':
        try:ensure_migrated()
        except Exception:
            if PLAN.exists() and json.loads(PLAN.read_text())['phase'] in ('stopping','stopped','migrated'):rollback_runtime()
            raise
    elif action=='verify':verify(sys.argv[2])
    elif action=='cleanup':cleanup(sys.argv[2])
    elif action=='rollback':rollback_runtime()
    else:raise SystemExit('Unknown action')
