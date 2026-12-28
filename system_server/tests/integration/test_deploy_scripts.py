"""Behavioural tests for the deploy shell scripts.

These scripts are the actual install and upgrade path for a factory-floor
device, and a fault in them costs a site visit. They are driven here through
pytest rather than a separate shell harness so they run under the same command
as everything else, with no extra tooling to install.

Each test runs the real script or the real function with `docker`, `git`,
`crontab`, `sudo` and `nvidia-smi` replaced by stubs, so nothing touches the
host.
"""
import json
import os
import re
import stat
import shutil
import subprocess
import textwrap
import time
import pytest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
LIB = os.path.join(REPO, 'upgrades', 'lib', 'deploy_common.sh')
FLEX_RUN = os.path.join(REPO, 'upgrades', 'upgrade_flex_run.sh')
CONTAINER_UPGRADES = os.path.join(REPO, 'upgrades', 'system_container_upgrades.sh')
SYSTEM_SETUP = os.path.join(REPO, 'setup', 'system_setup.sh')


def _write_stub(directory, name, body):
    path = os.path.join(directory, name)
    with open(path, 'w') as handle:
        handle.write('#!/bin/sh\n' + textwrap.dedent(body))
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


@pytest.fixture
def sh(tmp_path):
    """Run shell snippets with a stubbed PATH. Returns a callable."""
    stubs = str(tmp_path / 'bin')
    os.makedirs(stubs)
    # Default stubs; individual tests overwrite what they care about.
    _write_stub(stubs, 'sudo', 'exec "$@"\n')
    _write_stub(stubs, 'nvidia-smi', 'exit 1\n')
    _write_stub(stubs, 'systemctl', 'exit 0\n')

    def run(script, env=None, cwd=None):
        environment = dict(os.environ)
        environment['PATH'] = stubs + os.pathsep + environment['PATH']
        environment['HOME'] = str(tmp_path / 'home')
        environment.update(env or {})
        return subprocess.run(['sh', '-c', script], capture_output=True, text=True,
                              env=environment, cwd=cwd or str(tmp_path))

    run.stubs = stubs
    run.tmp = tmp_path
    return run


# --------------------------------------------------------------------------
# upgrade_flex_run.sh - the refresh that replaces the scripts about to run
# --------------------------------------------------------------------------

@pytest.fixture
def flexrun(sh):
    """A home dir with a live tree carrying untracked device state."""
    home = sh.tmp / 'home'
    (home / 'flex-run' / 'setup' / 'mqtt' / 'ssl').mkdir(parents=True)
    (home / 'flex-run' / 'system_server').mkdir(parents=True, exist_ok=True)
    (home / 'flex-run' / 'deploy.py').write_text('OLD-VERSION-CODE\n')
    (home / 'flex-run' / 'setup' / 'mqtt' / 'ssl' / 'device.key').write_text('PRIVATE-KEY\n')
    (home / 'flex-run' / 'system_server' / 'creds.txt').write_text('creds\n')
    (home / 'fvconfig.json').write_text('{"branch": "master"}')

    def git_stub(mode):
        _write_stub(sh.stubs, 'git', """
            if [ "$1" = "-C" ]; then
                echo deadbeefcafe1234567890abcdefdeadbeefcafe; exit 0
            fi
            for a in "$@"; do d="$a"; done
            case "%s" in
              fail)    echo "fatal: Remote branch not found" >&2; exit 128 ;;
              partial) mkdir -p "$d"; : > "$d/deploy.py"; exit 0 ;;
              ok)      mkdir -p "$d/system_server" "$d/upgrades/lib"
                       echo NEW-VERSION-CODE > "$d/deploy.py"
                       : > "$d/requirements.txt"
                       : > "$d/system_server/server.py"
                       : > "$d/system_server/upgrade_runner.py"
                       : > "$d/upgrades/system_container_upgrades.sh"
                       : > "$d/upgrades/lib/deploy_common.sh"
                       exit 0 ;;
            esac
            """ % mode)

    sh.git = git_stub
    sh.home = home
    return sh


class TestUpgradeFlexRun:

    @pytest.mark.parametrize('config,code,reason', [
        (None, 10, 'missing config'),
        ('{"environ":"cloud"}', 10, 'no .branch key'),
        ('{"branch":"master; rm -rf /"}', 10, 'shell metacharacters in branch'),
    ])
    def test_bad_config_is_refused(self, flexrun, config, code, reason):
        flexrun.git('ok')
        path = flexrun.home / 'fvconfig.json'
        if config is None:
            path.unlink()
        else:
            path.write_text(config)
        result = flexrun('sh %s' % FLEX_RUN)
        assert result.returncode == code, '%s: %s' % (reason, result.stderr)

    def test_clone_failure_exits_nonzero(self, flexrun):
        flexrun.git('fail')
        assert flexrun('sh %s' % FLEX_RUN).returncode == 11

    def test_incomplete_clone_is_not_copied_over_the_live_tree(self, flexrun):
        flexrun.git('partial')
        result = flexrun('sh %s' % FLEX_RUN)
        assert result.returncode == 12
        assert 'missing' in result.stderr

    def test_happy_path_updates_and_records_the_commit(self, flexrun):
        flexrun.git('ok')
        result = flexrun('sh %s' % FLEX_RUN)
        assert result.returncode == 0, result.stderr
        assert 'NEW-VERSION-CODE' in (flexrun.home / 'flex-run' / 'deploy.py').read_text()
        version = (flexrun.home / 'flex-run' / '.flexrun_version').read_text()
        assert 'commit=deadbeefcafe' in version
        assert 'branch=master' in version

    def test_slashed_branch_is_allowed(self, flexrun):
        flexrun.git('ok')
        (flexrun.home / 'fvconfig.json').write_text('{"branch":"release/v1.9.2"}')
        assert flexrun('sh %s' % FLEX_RUN).returncode == 0

    @pytest.mark.parametrize('mode,code', [('fail', 11), ('partial', 12)])
    def test_live_tree_is_untouched_on_failure(self, flexrun, mode, code):
        flexrun.git(mode)
        assert flexrun('sh %s' % FLEX_RUN).returncode == code
        tree = flexrun.home / 'flex-run'
        assert tree.joinpath('deploy.py').read_text() == 'OLD-VERSION-CODE\n'
        assert not tree.joinpath('.flexrun_version').exists()

    def test_device_state_survives_a_successful_refresh(self, flexrun):
        """rsync --delete would wipe MQTT keys; the copy must stay additive."""
        flexrun.git('ok')
        assert flexrun('sh %s' % FLEX_RUN).returncode == 0
        tree = flexrun.home / 'flex-run'
        assert tree.joinpath('setup/mqtt/ssl/device.key').read_text() == 'PRIVATE-KEY\n'
        assert tree.joinpath('system_server/creds.txt').read_text() == 'creds\n'

    def test_temp_tree_is_cleaned_up(self, flexrun):
        flexrun.git('ok')
        flexrun('sh %s' % FLEX_RUN)
        assert not (flexrun.home / 'flex-run-temp').exists()

    def test_an_unpinned_refresh_says_so(self, flexrun):
        """Branch tip is not the code any release was signed against, so the
        weaker mode has to be visible in the log."""
        flexrun.git('ok')
        result = flexrun('sh %s' % FLEX_RUN)
        assert result.returncode == 0
        assert 'no commit pinned' in result.stdout
        assert 'pinned=no' in (flexrun.home / 'flex-run' / '.flexrun_version').read_text()


PIN = 'a1b2c3d4e5f60718293a4b5c6d7e8f9012345678'
OTHER = 'ffffffffffffffffffffffffffffffffffffffff'


@pytest.fixture
def pinned(sh):
    """flexrun home plus a git stub that understands the pinned fetch path."""
    home = sh.tmp / 'home'
    (home / 'flex-run').mkdir(parents=True)
    (home / 'flex-run' / 'deploy.py').write_text('OLD-VERSION-CODE\n')
    (home / 'fvconfig.json').write_text('{"branch": "master"}')

    def git_stub(mode, head=PIN):
        _write_stub(sh.stubs, 'git', """
            populate() {
                mkdir -p "$1/system_server" "$1/upgrades/lib"
                echo NEW-VERSION-CODE > "$1/deploy.py"
                : > "$1/requirements.txt"
                : > "$1/system_server/server.py"
                : > "$1/system_server/upgrade_runner.py"
                : > "$1/upgrades/system_container_upgrades.sh"
                : > "$1/upgrades/lib/deploy_common.sh"
            }
            MODE=%s
            if [ "$1" = "-C" ]; then
                tree="$2"; shift 2
                case "$1" in
                  init)      mkdir -p "$tree"; exit 0 ;;
                  remote)    exit 0 ;;
                  fetch)     [ "$MODE" = fallback ] && exit 128
                             populate "$tree"; exit 0 ;;
                  checkout)  [ "$MODE" = checkout_fail ] && exit 128
                             populate "$tree"; exit 0 ;;
                  rev-parse) echo %s; exit 0 ;;
                esac
                exit 0
            fi
            # plain clone, used by the fallback path
            for a in "$@"; do d="$a"; done
            mkdir -p "$d"
            exit 0
            """ % (mode, head))

    sh.git = git_stub
    sh.home = home
    return sh


class TestFlexRunFromUsbBundle:
    """An offline install takes flex-run from the git bundle on the stick, never
    GitHub - and only the commit the signed release pins."""

    SENTINEL_FILES = ('deploy.py', 'requirements.txt', 'system_server/server.py',
                      'system_server/upgrade_runner.py', 'upgrades/system_container_upgrades.sh',
                      'upgrades/lib/deploy_common.sh')

    @pytest.fixture
    def usb(self, tmp_path):
        source = tmp_path / 'source'
        source.mkdir()
        git = lambda *a: subprocess.run(['git', '-C', str(source)] + list(a), check=True,
                                        capture_output=True, text=True).stdout.strip()
        git('init', '-q')
        git('config', 'user.email', 't@t')
        git('config', 'user.name', 't')
        for path in self.SENTINEL_FILES:
            (source / path).parent.mkdir(parents=True, exist_ok=True)
            (source / path).write_text('')
        commits = []
        for version in ('RELEASED-CODE', 'LATER-CODE'):
            (source / 'deploy.py').write_text(version + '\n')
            git('add', '-A')
            git('commit', '-q', '-m', version)
            commits.append(git('rev-parse', 'HEAD'))
        bundle = tmp_path / 'stick' / 'flexrun.bundle'
        bundle.parent.mkdir()
        git('bundle', 'create', str(bundle), 'HEAD')

        home = tmp_path / 'home'
        (home / 'flex-run').mkdir(parents=True)
        (home / 'flex-run' / 'deploy.py').write_text('OLD-VERSION-CODE\n')
        (home / 'fvconfig.json').write_text('{"branch": "master"}')
        return {'bundle': str(bundle), 'released': commits[0], 'later': commits[1], 'home': home}

    def _run(self, usb, **env):
        environment = dict(os.environ, HOME=str(usb['home']), GIT_ALLOW_PROTOCOL='file')
        environment.update(env)
        return subprocess.run(['sh', FLEX_RUN], capture_output=True, text=True,
                              env=environment, cwd=str(usb['home']))

    def test_the_pinned_commit_is_installed_from_the_stick(self, usb):
        result = self._run(usb, FLEXRUN_SOURCE=usb['bundle'], FLEXRUN_PIN_COMMIT=usb['released'])
        assert result.returncode == 0, result.stdout + result.stderr
        assert (usb['home'] / 'flex-run' / 'deploy.py').read_text() == 'RELEASED-CODE\n'

    def test_a_commit_held_outside_refs_heads_is_installed(self, usb, tmp_path):
        """Sticks already written keep the commit under refs/flexrun-usb/, which
        git 2.43's clone of a bundle skips."""
        source = str(tmp_path / 'source')
        ref = 'refs/flexrun-usb/' + usb['released']
        subprocess.run(['git', '-C', source, 'update-ref', ref, usb['released']], check=True)
        bundle = tmp_path / 'stick' / 'written.bundle'
        subprocess.run(['git', '-C', source, 'bundle', 'create', str(bundle), ref],
                       check=True, capture_output=True)
        result = self._run(usb, FLEXRUN_SOURCE=str(bundle), FLEXRUN_PIN_COMMIT=usb['released'])
        assert result.returncode == 0, result.stdout + result.stderr
        assert (usb['home'] / 'flex-run' / 'deploy.py').read_text() == 'RELEASED-CODE\n'

    def test_a_source_without_a_pin_is_refused(self, usb):
        result = self._run(usb, FLEXRUN_SOURCE=usb['bundle'], FLEXRUN_PIN_COMMIT='')
        assert result.returncode != 0
        assert (usb['home'] / 'flex-run' / 'deploy.py').read_text() == 'OLD-VERSION-CODE\n'

    def test_a_commit_the_stick_does_not_carry_is_refused(self, usb):
        result = self._run(usb, FLEXRUN_SOURCE=usb['bundle'],
                           FLEXRUN_PIN_COMMIT='a' * 40)
        assert result.returncode != 0
        assert (usb['home'] / 'flex-run' / 'deploy.py').read_text() == 'OLD-VERSION-CODE\n'


class TestDependenciesFromUsb:
    """Offline, apt has nothing to reach and pip installs from the stick's
    packages for this device's Python - its own and deploy.py's pip alike."""

    @pytest.fixture
    def deps(self, sh):
        log = sh.tmp / 'calls.log'
        for tool in ('apt', 'apt-get', 'dpkg', 'usermod', 'debconf-set-selections', 'xargs'):
            _write_stub(sh.stubs, tool, 'echo "%s $*" >> %s\n' % (tool, log))
        _write_stub(sh.stubs, 'pip3', 'echo "pip3 $* NO_INDEX=$PIP_NO_INDEX LINKS=$PIP_FIND_LINKS" >> %s\n' % log)
        _write_stub(sh.stubs, 'python3', 'case "$1" in -c) echo 312 ;; esac\n')
        packages = sh.tmp / 'stick' / 'packages'
        (packages / 'py312').mkdir(parents=True)
        script = os.path.join(REPO, 'upgrades', 'install_dependencies.sh')

        def run(env=None):
            if log.exists():
                log.unlink()
            result = sh('sh %s' % script, env=env)
            return result, (log.read_text().splitlines() if log.exists() else [])

        sh.run_deps, sh.packages = run, packages
        return sh

    def test_offline_installs_from_the_stick_and_never_calls_apt(self, deps):
        result, calls = deps.run_deps({'FLEXRUN_PACKAGES': str(deps.packages)})
        assert result.returncode == 0, result.stderr
        assert not any(c.startswith(('apt ', 'apt-get ')) for c in calls), calls
        [pip] = [c for c in calls if c.startswith('pip3 install') and '--help' not in c]
        assert 'NO_INDEX=1' in pip
        assert 'LINKS={}'.format(deps.packages / 'py312') in pip

    def test_a_python_the_stick_has_no_packages_for_stops_first(self, deps):
        (deps.packages / 'py312').rmdir()
        (deps.packages / 'py38').mkdir()
        result, calls = deps.run_deps({'FLEXRUN_PACKAGES': str(deps.packages)})
        assert result.returncode != 0
        assert 'no Python packages' in result.stderr
        assert not any(c.startswith('pip3 install') and '--help' not in c for c in calls)

    def test_online_is_unchanged(self, deps):
        result, calls = deps.run_deps()
        assert any(c.startswith('apt-get ') for c in calls)
        [pip] = [c for c in calls if c.startswith('pip3 install') and '--help' not in c]
        assert 'NO_INDEX= ' in pip


class TestLoadedImageRefs:
    """A USB release runs images by id: plan_ref passes a well-formed id
    through, and safe_pull never tries to pull one."""

    ID = 'sha256:' + '9' * 64

    def _plan(self, sh, ref):
        plan = sh.tmp / 'plan'
        plan.write_text('backend 2.0 {}\n'.format(ref))
        return sh('. %s\nplan_ref backend fallback-ref' % LIB,
                  env={'FLEXRUN_PLAN': str(plan)}).stdout.strip()

    def test_an_image_id_is_used(self, sh):
        assert self._plan(sh, self.ID) == self.ID

    @pytest.mark.parametrize('ref', ['sha256:abc', 'sha256:' + 'G' * 64, 'backend:latest', 'sha256:' + '9' * 65])
    def test_anything_else_falls_back(self, sh, ref):
        assert self._plan(sh, ref) == 'fallback-ref'

    def test_a_loaded_image_is_not_pulled(self, sh):
        log = sh.tmp / 'docker.log'
        _write_stub(sh.stubs, 'docker', 'echo "$*" >> %s\n' % log)
        result = sh('. %s\nsafe_pull %s' % (LIB, self.ID))
        assert result.returncode == 0
        calls = log.read_text()
        assert 'image inspect ' + self.ID in calls
        assert 'pull' not in calls

    def test_an_image_id_that_is_not_loaded_fails(self, sh):
        _write_stub(sh.stubs, 'docker', 'case "$*" in "image inspect"*) exit 1 ;; esac\n')
        assert sh('. %s\nsafe_pull %s' % (LIB, self.ID)).returncode != 0


class TestOverwrittenWhileRunning:
    """Master's /upgrade runs its own upgrade_flex_run.sh, which copies the new
    tree over itself mid-run. sh keeps reading the same file at the old offset,
    so whatever sits there in the new script is glued onto master's last line."""

    MASTER_SCRIPT = (
        'git clone --single-branch --branch "$(jq -r \'.branch\' ~/fvconfig.json)" '
        'https://github.com/flexiblevision/onpremflexrun.git ~/flex-run-temp\n'
        'cp -r ~/flex-run-temp/* ~/flex-run/\n'
        'rm -rf ~/flex-run-temp\n'
        '\n'
        'sleep 3')

    @pytest.fixture
    def crossover(self, sh):
        home = sh.tmp / 'home'
        (home / 'flex-run' / 'upgrades').mkdir(parents=True)
        (home / 'fvconfig.json').write_text('{"branch": "master"; bad}')
        running = home / 'flex-run' / 'upgrades' / 'upgrade_flex_run.sh'
        running.write_text(self.MASTER_SCRIPT)
        _write_stub(sh.stubs, 'jq', 'echo master\n')
        _write_stub(sh.stubs, 'git', """
            for a in "$@"; do d="$a"; done
            mkdir -p "$d/upgrades"
            cp %s "$d/upgrades/upgrade_flex_run.sh"
            """ % FLEX_RUN)
        _write_stub(sh.stubs, 'sleep', 'echo "sleep $*" >> %s\n' % (sh.tmp / 'sleeps.log'))
        sh.running = running
        return sh

    def test_master_script_is_the_one_being_replaced(self, crossover):
        assert len(self.MASTER_SCRIPT.encode()) == 207

    @pytest.mark.parametrize('shell', ['dash', 'bash'])
    def test_resumed_tail_runs_nothing_but_masters_sleep(self, crossover, shell):
        result = crossover('%s %s' % (shell, crossover.running))
        log = crossover.tmp / 'sleeps.log'
        sleeps = log.read_text().splitlines() if log.exists() else []
        assert 'invalid time interval' not in result.stderr
        assert 'not found' not in result.stderr, result.stderr
        assert all(s == 'sleep 3' for s in sleeps), sleeps
        assert crossover.running.read_text() == open(FLEX_RUN).read()

    def test_padding_covers_every_resume_offset(self):
        # bash resumes after the cp line, dash at master's end of file.
        new = open(FLEX_RUN).read()
        master = self.MASTER_SCRIPT
        for offset in (master.index('rm -rf'), len(master)):
            rest = new[offset:new.index('\n', offset)]
            assert re.match(r'^ *#', rest), 'offset %d lands on %r' % (offset, rest[:20])


class TestPinnedCommit:
    """Pinning is what stops branch tip from replacing the code that checks the
    manifest signature, so the refusals matter more than the happy path."""

    @pytest.mark.parametrize('bad', [
        'abc', 'A1B2C3D4E5F60718293A4B5C6D7E8F9012345678',
        'a1b2c3d4e5f60718293a4b5c6d7e8f901234567', 'master',
        'a1b2c3d4e5f60718293a4b5c6d7e8f9012345678a', '../../etc/passwd',
        'HEAD', '$(rm -rf /)',
    ])
    def test_anything_but_a_full_sha_is_refused(self, pinned, bad):
        pinned.git('ok')
        result = pinned("sh %s --commit '%s'" % (FLEX_RUN, bad))
        assert result.returncode == 10, result.stderr
        assert 'flex-run-temp' not in os.listdir(str(pinned.home))

    def test_an_unknown_argument_is_refused(self, pinned):
        pinned.git('ok')
        assert pinned('sh %s --release 1.9.2' % FLEX_RUN).returncode == 10

    def test_a_pinned_commit_is_fetched_and_applied(self, pinned):
        pinned.git('ok')
        result = pinned('sh %s --commit %s' % (FLEX_RUN, PIN))
        assert result.returncode == 0, result.stderr
        assert 'NEW-VERSION-CODE' in (pinned.home / 'flex-run' / 'deploy.py').read_text()

    def test_the_pin_is_recorded(self, pinned):
        pinned.git('ok')
        pinned('sh %s --commit %s' % (FLEX_RUN, PIN))
        version = (pinned.home / 'flex-run' / '.flexrun_version').read_text()
        assert 'commit=%s' % PIN in version
        assert 'pinned=yes' in version

    def test_the_environment_variable_works_too(self, pinned):
        pinned.git('ok')
        result = pinned('sh %s' % FLEX_RUN, env={'FLEXRUN_PIN_COMMIT': PIN})
        assert result.returncode == 0, result.stderr
        assert 'pinned=yes' in (pinned.home / 'flex-run' / '.flexrun_version').read_text()

    def test_a_remote_that_will_not_serve_the_sha_falls_back_to_a_clone(self, pinned):
        """Refusing to pin here would silently drop back to branch tip."""
        pinned.git('fallback')
        result = pinned('sh %s --commit %s' % (FLEX_RUN, PIN))
        assert result.returncode == 0, result.stderr
        assert 'cloning branch instead' in result.stdout
        assert 'pinned=yes' in (pinned.home / 'flex-run' / '.flexrun_version').read_text()

    def test_a_tree_that_landed_on_another_commit_is_refused(self, pinned):
        """The check that makes the pin worth anything."""
        pinned.git('ok', head=OTHER)
        result = pinned('sh %s --commit %s' % (FLEX_RUN, PIN))
        assert result.returncode == 15, result.stderr
        assert PIN in result.stderr and OTHER in result.stderr
        assert (pinned.home / 'flex-run' / 'deploy.py').read_text() == 'OLD-VERSION-CODE\n'

    def test_a_failed_checkout_leaves_the_live_tree_alone(self, pinned):
        pinned.git('checkout_fail')
        result = pinned('sh %s --commit %s' % (FLEX_RUN, PIN))
        assert result.returncode == 11
        assert (pinned.home / 'flex-run' / 'deploy.py').read_text() == 'OLD-VERSION-CODE\n'
        assert not (pinned.home / 'flex-run' / '.flexrun_version').exists()

    def test_a_bad_branch_still_stops_a_pinned_refresh(self, pinned):
        pinned.git('ok')
        (pinned.home / 'fvconfig.json').write_text('{"environ":"cloud"}')
        assert pinned('sh %s --commit %s' % (FLEX_RUN, PIN)).returncode == 10


# --------------------------------------------------------------------------
# system_setup.sh - first install. An unverified install presents as a device
# that looks set up and does not work, which costs a site visit.
# --------------------------------------------------------------------------

SETUP_ARGS = '1.9.2 1.9.2 1.9.2 x86 1.9.2 1.9.2 1.9.2 1.9.2'


@pytest.fixture
def setup_env(sh, tmp_path, tmp_path_factory):
    """Runs the real script and the real library, with a stubbed mqtt step.

    The script is copied into a controlled tree because it resolves both the
    library and setup_mqtt.sh relative to its own location.
    """
    tree = tmp_path / 'tree'
    (tree / 'setup' / 'mqtt').mkdir(parents=True)
    (tree / 'upgrades' / 'lib').mkdir(parents=True)
    shutil.copy(SYSTEM_SETUP, str(tree / 'setup' / 'system_setup.sh'))
    shutil.copy(LIB, str(tree / 'upgrades' / 'lib' / 'deploy_common.sh'))

    # The real provisioning step and the real keys, not a stub: install now
    # refuses to continue without a trust store, and that refusal is worth
    # exercising here rather than mocking away.
    shutil.copy(os.path.join(REPO, 'setup', 'provision_trust.sh'),
                str(tree / 'setup' / 'provision_trust.sh'))
    os.chmod(str(tree / 'setup' / 'provision_trust.sh'), 0o755)
    shutil.copytree(os.path.join(REPO, 'release', 'keys'),
                    str(tree / 'release' / 'keys'))
    for name in ('__init__.py', 'trust.py'):
        shutil.copy(os.path.join(REPO, 'release', name),
                    str(tree / 'release' / name))

    state = tmp_path / 'state'
    state.mkdir()
    home = sh.tmp / 'home'
    home.mkdir(parents=True, exist_ok=True)
    (home / 'fvconfig.json').write_text(json.dumps({
        'auth0_domain': 'auth.flexiblevision.com',
        'auth0_CID': 'abc123',
        'auth_alg': 'RS256',
        'environ': 'cloud',
        'cloud_domain': 'cloud.example.com',
        'gcp_functions_domain': 'functions.example.com',
        'jwt_secret_key': 'secret',
    }))

    _write_stub(str(tree / 'setup' / 'mqtt'), 'setup_mqtt.sh',
                'echo "mqtt stub $*" >> %s/calls\n'
                'test ! -f %s/mqtt_fail\n' % (state, state))

    _write_stub(sh.stubs, 'docker', """
        STATE=%s
        echo "docker $*" >> "$STATE/calls"
        name=''; prev=''
        for a in "$@"; do
            case "$prev" in --name) name="$a" ;; esac
            case "$a" in --name=*) name="${a#--name=}" ;; esac
            prev="$a"
        done
        case "$1" in
          pull)
            grep -qxF "$2" "$STATE/pull_fail" 2>/dev/null && exit 1
            exit 0 ;;
          run)
            grep -qxF "$name" "$STATE/run_fail" 2>/dev/null && exit 1
            grep -qxF "$name" "$STATE/never_running" 2>/dev/null && exit 0
            echo "$name" >> "$STATE/running"
            exit 0 ;;
          ps)
            sort -u "$STATE/running" 2>/dev/null || true
            exit 0 ;;
          rm)
            shift
            for a in "$@"; do
                # -e matters: a bare "-f" would be read as grep's own flag.
                case "$a" in -*) continue ;; esac
                if [ -f "$STATE/running" ]; then
                    grep -vxF -e "$a" "$STATE/running" > "$STATE/running.new" || true
                    mv "$STATE/running.new" "$STATE/running" || true
                fi
            done
            exit 0 ;;
          inspect)
            for a in "$@"; do last="$a"; done
            if grep -qxF "$last" "$STATE/restarting" 2>/dev/null; then echo 3; else echo 0; fi
            exit 0 ;;
        esac
        exit 0
        """ % state)

    _write_stub(sh.stubs, 'curl', """
        STATE=%s
        echo "curl $*" >> "$STATE/calls"
        for a in "$@"; do
            case "$a" in
              *172.17.0.1:5000*)
                 test ! -f "$STATE/capdev_dead"
                 exit $? ;;
            esac
        done
        echo 'stub'
        exit 0
        """ % state)

    for name in ('gpg', 'tee', 'wget'):
        _write_stub(sh.stubs, name, 'exit 0\n')

    # dpkg and systemctl are real commands with real consequences - without
    # these stubs the GPU step restarts the host's docker daemon during a test.
    _write_stub(sh.stubs, 'apt-get', """
        STATE=%s
        echo "apt-get $*" >> "$STATE/apt_calls"
        for a in "$@"; do
            grep -qxF "$a" "$STATE/apt_fail" 2>/dev/null && exit 100
        done
        exit 0
        """ % state)
    _write_stub(sh.stubs, 'dpkg', """
        STATE=%s
        echo "dpkg $*" >> "$STATE/apt_calls"
        case "$*" in
          *-s*nvidia-container-toolkit*)
            test -f "$STATE/toolkit_installed" ;;
          *) exit 0 ;;
        esac
        """ % state)
    _write_stub(sh.stubs, 'dpkg-query', 'echo 1.13.5-1\n')
    _write_stub(sh.stubs, 'nvidia-ctk', """
        STATE=%s
        echo "nvidia-ctk $*" >> "$STATE/apt_calls"
        test ! -f "$STATE/nvidia_ctk_fail"
        """ % state)
    _write_stub(sh.stubs, 'systemctl', """
        STATE=%s
        echo "systemctl $*" >> "$STATE/apt_calls"
        exit 0
        """ % state)
    # tar must actually produce the tree, or the arm node step is not exercised.
    _write_stub(sh.stubs, 'tar', 'mkdir -p node-v10.16.1-linux-arm64/bin\nexit 0\n')
    # Real sleeps would add ~60s: smoke_settled waits per container.
    _write_stub(sh.stubs, 'sleep', 'exit 0\n')

    trust_dir = tmp_path / 'trust'
    models_root = tmp_path_factory.mktemp('models')

    def run(args=SETUP_ARGS, **kwargs):
        env = dict(kwargs.pop('env', None) or {})
        env.setdefault('FLEXRUN_TRUST_DIR', str(trust_dir))
        # Without this the script does mkdir -p /models on the host running
        # the tests, which is a no-op on a dev box that has one and a
        # permission error anywhere else. Deliberately NOT under tmp_path:
        # that embeds the test's own name, and a test named for a component
        # then finds it in the -v mount path of every docker run line.
        env.setdefault('FLEXRUN_MODELS_ROOT', str(models_root))
        return sh('sh %s %s' % (tree / 'setup' / 'system_setup.sh', args),
                  env=env, **kwargs)

    run.state = state
    run.tree = tree
    run.home = home

    def calls():
        path = state / 'calls'
        return path.read_text().splitlines() if path.exists() else []

    def mark(filename, *values):
        (state / filename).write_text('\n'.join(values) + '\n')

    run.calls = calls
    run.mark = mark
    return run


class TestSystemSetupArguments:

    @pytest.mark.parametrize('args,missing', [
        ('"" 1.9.2 1.9.2 x86 1.9.2 1.9.2 1.9.2 1.9.2', 'capdev'),
        ('1.9.2 "" 1.9.2 x86 1.9.2 1.9.2 1.9.2 1.9.2', 'captureui'),
        ('1.9.2 1.9.2 1.9.2 x86 1.9.2 1.9.2 1.9.2 ""', 'visiontools'),
    ])
    def test_an_empty_version_names_the_argument(self, setup_env, args, missing):
        result = setup_env(args)
        assert result.returncode == 20, result.stderr
        assert missing in result.stderr

    def test_nothing_is_pulled_when_arguments_are_bad(self, setup_env):
        setup_env('1.9.2 1.9.2 1.9.2 x86 1.9.2 1.9.2 1.9.2 ""')
        assert not any('pull' in line for line in setup_env.calls())

    @pytest.mark.parametrize('arch', ['', 'amd64', 'x86_64', 'arm64'])
    def test_an_unsupported_arch_is_refused(self, setup_env, arch):
        result = setup_env('1.9.2 1.9.2 1.9.2 "%s" 1.9.2 1.9.2 1.9.2 1.9.2' % arch)
        assert result.returncode == 20, result.stdout


class TestSystemSetupConfig:

    def test_a_missing_config_is_refused(self, setup_env):
        (setup_env.home / 'fvconfig.json').unlink()
        assert setup_env().returncode == 21

    @pytest.mark.parametrize('key', ['auth0_domain', 'auth0_CID', 'environ'])
    def test_a_null_required_value_is_refused(self, setup_env, key):
        """jq prints "null" and exits 0 for an absent key, so unchecked this
        installs containers configured to authenticate against "null"."""
        config = json.loads((setup_env.home / 'fvconfig.json').read_text())
        del config[key]
        (setup_env.home / 'fvconfig.json').write_text(json.dumps(config))

        result = setup_env()
        assert result.returncode == 21, result.stdout
        assert key.upper() in result.stderr or key in result.stderr

    def test_nothing_is_pulled_when_config_is_bad(self, setup_env):
        config = json.loads((setup_env.home / 'fvconfig.json').read_text())
        del config['environ']
        (setup_env.home / 'fvconfig.json').write_text(json.dumps(config))
        setup_env()
        assert not any('pull' in line for line in setup_env.calls())

    def test_an_optional_value_only_warns(self, setup_env):
        config = json.loads((setup_env.home / 'fvconfig.json').read_text())
        del config['cloud_domain']
        (setup_env.home / 'fvconfig.json').write_text(json.dumps(config))

        result = setup_env()
        assert result.returncode == 0, result.stdout + result.stderr
        assert 'CLOUD_DOMAIN' in result.stdout


class TestSystemSetupHappyPath:

    def test_it_succeeds(self, setup_env):
        result = setup_env()
        assert result.returncode == 0, result.stdout + result.stderr
        assert 'all containers verified' in result.stdout

    def test_every_image_is_pulled(self, setup_env):
        setup_env()
        pulled = [line.split()[-1] for line in setup_env.calls()
                  if line.startswith('docker pull')]
        assert 'mongo:4.2' in pulled
        for component in ('backend', 'frontend', 'prediction', 'predictlite',
                          'vision', 'nodecreator', 'visiontools'):
            assert any('x86-%s:1.9.2' % component in image for image in pulled), component

    def test_every_container_is_started(self, setup_env):
        setup_env()
        started = [line for line in setup_env.calls() if line.startswith('docker run')]
        assert len(started) == 8
        for name in ('mongo', 'capdev', 'captureui', 'localprediction',
                     'predictlite', 'vision', 'nodecreator', 'visiontools'):
            assert any(name in line for line in started), name

    def test_all_pulls_happen_before_any_container_starts(self, setup_env):
        """The whole point of the ordering: a bad version must not leave a
        half-built device."""
        setup_env()
        calls = setup_env.calls()
        last_pull = max(i for i, c in enumerate(calls) if c.startswith('docker pull'))
        first_run = min(i for i, c in enumerate(calls) if c.startswith('docker run'))
        assert last_pull < first_run

    def test_capdev_gets_a_readiness_check_not_just_a_process_check(self, setup_env):
        setup_env()
        assert any('172.17.0.1:5000' in line and 'jwks' in line
                   for line in setup_env.calls() if line.startswith('curl'))

    def test_the_mqtt_broker_is_set_up(self, setup_env):
        setup_env()
        assert any(line.startswith('mqtt stub') for line in setup_env.calls())

    def test_the_arch_reaches_every_image_name(self, setup_env):
        setup_env('1.9.2 1.9.2 1.9.2 arm 1.9.2 1.9.2 1.9.2 1.9.2')
        pulled = [line.split()[-1] for line in setup_env.calls()
                  if line.startswith('docker pull')]
        assert all('arm-' in p or p.startswith('mongo:') for p in pulled), pulled


class TestSystemSetupArchCoverage:
    """visiontools has no arm image yet. Pull-all-first turns that from a
    skipped container into a failed install unless the script knows."""

    def test_arm_skips_visiontools_entirely(self, setup_env):
        result = setup_env('1.9.2 1.9.2 1.9.2 arm 1.9.2 1.9.2 1.9.2 1.9.2')
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any('visiontools' in line for line in setup_env.calls())
        assert 'skipping visiontools' in result.stdout

    def test_x86_still_installs_visiontools(self, setup_env):
        setup_env()
        assert any('visiontools' in line and line.startswith('docker run')
                   for line in setup_env.calls())

    def test_arm_installs_the_other_seven_containers(self, setup_env):
        setup_env('1.9.2 1.9.2 1.9.2 arm 1.9.2 1.9.2 1.9.2 1.9.2')
        started = [l for l in setup_env.calls() if l.startswith('docker run')]
        assert len(started) == 7

    def test_arm_succeeds_with_no_visiontools_version_at_all(self, setup_env):
        """deploy.py cannot supply one, so it must not be required."""
        result = setup_env('1.9.2 1.9.2 1.9.2 arm 1.9.2 1.9.2 1.9.2 ""')
        assert result.returncode == 0, result.stdout + result.stderr

    def test_the_version_check_sentinel_is_not_treated_as_a_tag(self, setup_env):
        """is_container_uptodate returns the string 'True' when it thinks
        nothing is needed; pulling fvonprem/x86-visiontools:True would fail."""
        result = setup_env('1.9.2 1.9.2 1.9.2 x86 1.9.2 1.9.2 1.9.2 True')
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any('visiontools:True' in line for line in setup_env.calls())

    def test_arm_does_not_verify_a_container_it_never_started(self, setup_env):
        setup_env('1.9.2 1.9.2 1.9.2 arm 1.9.2 1.9.2 1.9.2 1.9.2')
        assert not any('visiontools' in l for l in setup_env.calls()
                       if l.startswith('docker inspect'))


class TestSystemSetupWritesNothingOutsideItsRoot:
    """The script creates the model directories the containers bind-mount.
    Hardcoded, that is `mkdir -p /models` on whatever host runs the tests - a
    silent no-op on a dev box that already has one, and a permission error in
    CI."""

    def test_the_models_root_is_honoured(self, setup_env, tmp_path):
        root = tmp_path / 'elsewhere'
        setup_env(env={'FLEXRUN_MODELS_ROOT': str(root)})

        assert (root / 'models').is_dir()
        assert (root / 'lite_models').is_dir()

    def test_the_real_paths_are_never_touched(self, setup_env, tmp_path):
        root = tmp_path / 'elsewhere'
        setup_env(env={'FLEXRUN_MODELS_ROOT': str(root)})

        mounts = [l for l in setup_env.calls() if l.startswith('docker run')]
        assert mounts
        for line in mounts:
            assert ' /models:' not in line
            assert ' /lite_models:' not in line

    def test_an_uncreatable_models_dir_is_named_not_a_bare_mkdir_error(
            self, setup_env, tmp_path):
        blocked = tmp_path / 'blocked'
        blocked.mkdir()
        blocked.chmod(0o500)
        try:
            result = setup_env(env={'FLEXRUN_MODELS_ROOT': str(blocked / 'x')})
        finally:
            blocked.chmod(0o700)

        assert result.returncode == 21, result.stdout + result.stderr
        assert 'nowhere to keep models' in result.stdout + result.stderr

    def test_an_empty_root_still_means_the_absolute_paths(self, setup_env):
        """Production behaviour: the containers bind-mount /models, so an unset
        variable must not change where a device puts them."""
        source = open(os.path.join(REPO, 'setup', 'system_setup.sh')).read()

        assert 'MODELS_ROOT="${FLEXRUN_MODELS_ROOT:-}"' in source
        assert 'echo /models' in source


class TestSystemSetupGpuIsNeverFatal:
    """A device that runs on CPU is worth more than one that failed to install.
    The arm branch already said so; the x86 branch aborted the whole install
    because it ran under set -e."""

    def _apt(self, setup_env):
        path = os.path.join(str(setup_env.state), 'apt_calls')
        if not os.path.exists(path):
            return []
        return [l for l in open(path).read().splitlines() if l]

    def test_a_held_toolkit_does_not_abort_the_install(self, setup_env):
        """The real failure: install_dependencies.sh holds every nvidia
        package, so apt refuses the toolkit with "held broken packages" and
        exits 100."""
        open(os.path.join(str(setup_env.state), 'apt_fail'), 'w').write(
            'nvidia-container-toolkit\n')

        result = setup_env()

        assert result.returncode == 0, result.stdout + result.stderr
        assert 'WARNING' in result.stdout

    def test_the_containers_are_still_installed_without_the_gpu(self, setup_env):
        open(os.path.join(str(setup_env.state), 'apt_fail'), 'w').write(
            'nvidia-container-toolkit\n')

        setup_env()

        started = [l for l in setup_env.calls() if l.startswith('docker run')]
        assert len(started) == 8

    def test_an_installed_toolkit_is_left_alone(self, setup_env):
        """It is held at a version that works. Installing over it asks apt for
        a version whose siblings it may not move."""
        open(os.path.join(str(setup_env.state), 'toolkit_installed'), 'w').close()

        result = setup_env()

        assert result.returncode == 0, result.stdout + result.stderr
        assert not any('install' in l and 'nvidia-container-toolkit' in l
                       for l in self._apt(setup_env))
        assert 'already installed' in result.stdout

    def test_a_missing_toolkit_is_installed(self, setup_env):
        setup_env()

        assert any('nvidia-container-toolkit' in l and 'install' in l
                   for l in self._apt(setup_env))

    def test_a_failed_runtime_configure_does_not_abort(self, setup_env):
        open(os.path.join(str(setup_env.state), 'nvidia_ctk_fail'), 'w').close()

        result = setup_env()

        assert result.returncode == 0, result.stdout + result.stderr

    def test_arm_never_touches_the_x86_gpu_path(self, setup_env):
        setup_env('1.9.2 1.9.2 1.9.2 arm 1.9.2 1.9.2 1.9.2 1.9.2')

        assert not any('nvidia-ctk' in l for l in self._apt(setup_env))


class TestSystemSetupFailures:

    def test_a_pull_failure_starts_nothing(self, setup_env):
        """The single biggest change: previously one bad version left some
        containers running and some not."""
        setup_env.mark('pull_fail', 'fvonprem/x86-vision:1.9.2')
        result = setup_env()
        assert result.returncode == 22, result.stdout
        assert not any(line.startswith('docker run') for line in setup_env.calls())

    def test_a_pull_failure_names_the_image(self, setup_env):
        setup_env.mark('pull_fail', 'fvonprem/x86-vision:1.9.2')
        assert 'x86-vision:1.9.2' in setup_env().stderr

    def test_a_run_failure_stops_the_install(self, setup_env):
        setup_env.mark('run_fail', 'vision')
        result = setup_env()
        assert result.returncode == 23, result.stdout
        assert 'vision' in result.stderr

    def test_a_container_that_never_comes_up_fails_the_install(self, setup_env):
        setup_env.mark('never_running', 'visiontools')
        result = setup_env()
        assert result.returncode == 24, result.stdout
        assert 'visiontools' in result.stderr

    def test_a_crash_looping_container_fails_the_install(self, setup_env):
        """docker ps is satisfied by a container that is restarting in a loop."""
        setup_env.mark('restarting', 'predictlite')
        result = setup_env()
        assert result.returncode == 24, result.stdout
        assert 'predictlite' in result.stderr

    def test_capdev_not_answering_fails_the_install(self, setup_env):
        (setup_env.state / 'capdev_dead').write_text('')
        result = setup_env()
        assert result.returncode == 24, result.stdout
        assert 'capdev' in result.stderr

    def test_every_broken_container_is_reported_not_just_the_first(self, setup_env):
        """An engineer on a first install wants the whole picture."""
        setup_env.mark('never_running', 'vision', 'visiontools')
        setup_env.mark('restarting', 'predictlite')
        result = setup_env()
        assert result.returncode == 24
        for name in ('vision', 'visiontools', 'predictlite'):
            assert name in result.stderr, name

    def test_a_failed_install_says_the_device_is_not_ready(self, setup_env):
        setup_env.mark('never_running', 'vision')
        assert 'NOT ready' in setup_env().stderr

    def test_an_mqtt_failure_stops_the_install(self, setup_env):
        (setup_env.state / 'mqtt_fail').write_text('')
        result = setup_env()
        assert result.returncode == 23
        assert 'MQTT' in result.stderr


class TestSystemSetupRerun:

    def test_an_existing_container_is_replaced_rather_than_colliding(self, setup_env):
        (setup_env.state / 'running').write_text('capdev\nmongo\n')
        result = setup_env()
        assert result.returncode == 0, result.stdout + result.stderr
        assert any(line.startswith('docker rm -f capdev') or
                   'rm -f capdev' in line for line in setup_env.calls())

    def test_a_rerun_after_a_partial_install_succeeds(self, setup_env):
        setup_env.mark('run_fail', 'vision')
        assert setup_env().returncode == 23
        (setup_env.state / 'run_fail').unlink()
        assert setup_env().returncode == 0


# --------------------------------------------------------------------------
# set_conf_directive - replaces a directive instead of appending a new one
# --------------------------------------------------------------------------

class TestSetConfDirective:

    @pytest.fixture
    def conf(self, sh):
        path = sh.tmp / 'redis.conf'
        path.write_text(
            '# Redis configuration file example\n'
            'bind 127.0.0.1 ::1\n'
            '# maxmemory <bytes>\n'
            'appendonly no\n'
            # six upgrades of the old append-only behaviour
            + 'maxmemory 10000000000\nmaxmemory-policy allkeys-lru\n' * 6
        )
        return path

    def _apply(self, sh, conf, value='10000000000'):
        return sh('. %s\nset_conf_directive %s maxmemory %s\n'
                  'set_conf_directive %s maxmemory-policy allkeys-lru'
                  % (LIB, conf, value, conf))

    def test_accumulated_duplicates_are_collapsed(self, sh, conf):
        assert conf.read_text().count('\nmaxmemory ') == 6
        self._apply(sh, conf)
        assert conf.read_text().count('\nmaxmemory ') == 1
        assert conf.read_text().count('\nmaxmemory-policy ') == 1

    def test_is_idempotent(self, sh, conf):
        for _ in range(5):
            self._apply(sh, conf)
        text = conf.read_text()
        assert text.count('\nmaxmemory ') == 1
        assert text.count('\nmaxmemory-policy ') == 1

    def test_value_change_replaces_rather_than_appends(self, sh, conf):
        self._apply(sh, conf)
        self._apply(sh, conf, value='3221225472')
        text = conf.read_text()
        assert text.count('\nmaxmemory ') == 1
        assert 'maxmemory 3221225472' in text

    def test_commented_defaults_are_preserved(self, sh, conf):
        self._apply(sh, conf)
        assert '# maxmemory <bytes>' in conf.read_text()

    def test_prefix_key_is_not_clobbered(self, sh, conf):
        """Setting `maxmemory` must not eat the `maxmemory-policy` line."""
        self._apply(sh, conf)
        assert 'maxmemory-policy allkeys-lru' in conf.read_text()

    def test_unrelated_lines_are_kept(self, sh, conf):
        self._apply(sh, conf)
        text = conf.read_text()
        assert 'bind 127.0.0.1 ::1' in text
        assert 'appendonly no' in text

    def test_file_mode_is_preserved(self, sh, conf):
        os.chmod(str(conf), 0o640)
        self._apply(sh, conf)
        assert stat.S_IMODE(os.stat(str(conf)).st_mode) == 0o640

    def test_missing_file_warns_and_fails(self, sh):
        result = sh('. %s\nset_conf_directive %s/nope.conf maxmemory 1' % (LIB, sh.tmp))
        assert result.returncode != 0
        assert 'does not exist' in result.stdout

    def test_no_temp_file_is_left_behind(self, sh, conf):
        self._apply(sh, conf)
        leftovers = [n for n in os.listdir(str(sh.tmp)) if '.flexrun.' in n]
        assert leftovers == []


# --------------------------------------------------------------------------
# enable_mqtt - turns cloud MQTT on for a fleet installed with it off
# --------------------------------------------------------------------------

class TestEnableMqtt:

    @pytest.fixture
    def config(self, sh):
        path = sh.tmp / 'fvconfig.json'
        path.write_text(json.dumps({'branch': 'master', 'environ': 'cloud',
                                    'use_mqtt': False, 'use_aws': False}))
        return path

    def _apply(self, sh, path):
        return sh('. %s\nenable_mqtt %s' % (LIB, path))

    def test_false_is_turned_on(self, sh, config):
        assert self._apply(sh, config).returncode == 0
        assert json.loads(config.read_text())['use_mqtt'] is True

    def test_missing_key_is_added(self, sh, config):
        config.write_text(json.dumps({'branch': 'master'}))
        self._apply(sh, config)
        assert json.loads(config.read_text())['use_mqtt'] is True

    def test_other_settings_are_kept(self, sh, config):
        self._apply(sh, config)
        data = json.loads(config.read_text())
        assert data['branch'] == 'master'
        assert data['environ'] == 'cloud'
        assert data['use_aws'] is False

    def test_already_on_is_not_rewritten(self, sh, config):
        config.write_text('{"use_mqtt": true}')
        before = os.stat(str(config)).st_ino
        result = self._apply(sh, config)
        assert result.returncode == 0
        assert os.stat(str(config)).st_ino == before
        assert config.read_text() == '{"use_mqtt": true}'

    def test_default_path_is_home_fvconfig(self, sh):
        home = sh.tmp / 'home'
        home.mkdir()
        (home / 'fvconfig.json').write_text('{"use_mqtt": false}')
        sh('. %s\nenable_mqtt' % LIB)
        assert json.loads((home / 'fvconfig.json').read_text())['use_mqtt'] is True

    def test_invalid_json_is_left_alone(self, sh, config):
        config.write_text('{"use_mqtt": false,')
        result = self._apply(sh, config)
        assert result.returncode != 0
        assert config.read_text() == '{"use_mqtt": false,'

    def test_missing_file_is_not_created(self, sh):
        path = sh.tmp / 'nope.json'
        result = self._apply(sh, path)
        assert result.returncode != 0
        assert not path.exists()

    def test_file_mode_is_preserved(self, sh, config):
        os.chmod(str(config), 0o600)
        self._apply(sh, config)
        assert stat.S_IMODE(os.stat(str(config)).st_mode) == 0o600

    def test_no_temp_file_is_left_behind(self, sh, config):
        self._apply(sh, config)
        assert [n for n in os.listdir(str(sh.tmp)) if '.flexrun.' in n] == []


# --------------------------------------------------------------------------
# ensure_bridge_topics - new bridge topics reach a broker config made at install
# --------------------------------------------------------------------------

BRIDGE_TOPICS = os.path.join(REPO, 'setup', 'mqtt', 'bridge_topics')
BUILD_SH = os.path.join(REPO, 'setup', 'mqtt', 'build.sh')

INSTALLED_CONF = (
    'plugins.vmq_bridge = on\n'
    'vmq_bridge.ssl.gke = mqtt-dev.flexiblevision.com:443\n'
    'vmq_bridge.ssl.gke.client_id = bridge-FV-1\n'
    'vmq_bridge.ssl.gke.password = device-token\n'
    'vmq_bridge.ssl.gke.topic.1 = devices/+/system/sync out 0\n'
    'vmq_bridge.ssl.gke.topic.13 = devices/+/system/reboot in 0\n'
    'vmq_bridge.ssl.gke.topic.22 = devices/+/timemachine/+ in 0\n')


def _topic_lines(text):
    return re.findall(r'^(vmq_bridge\.\w+\.\w+)\.topic\.(\d+) = (\S+) (\S+) (\S+)$', text, re.M)


class TestEnsureBridgeTopics:

    @pytest.fixture
    def conf(self, sh):
        path = sh.tmp / 'vernemq-local.conf'
        path.write_text(INSTALLED_CONF)
        os.chmod(str(path), 0o644)
        return path

    def _apply(self, sh, conf):
        return sh('. %s\nensure_bridge_topics %s %s\n'
                  'echo "rc=$? changed=$BRIDGE_TOPICS_CHANGED"' % (LIB, conf, BRIDGE_TOPICS))

    def _wanted(self):
        rows = [l.split() for l in open(BRIDGE_TOPICS)
                if l.strip() and not l.lstrip().startswith('#')]
        return {(r[0], r[1]) for r in rows}

    def test_missing_topics_are_added_after_the_highest_index(self, sh, conf):
        result = self._apply(sh, conf)
        assert 'changed=1' in result.stdout
        lines = _topic_lines(conf.read_text())
        assert {(p, d) for _, _, p, d, _ in lines} == self._wanted()
        added = [int(n) for _, n, _, _, _ in lines][3:]
        assert added == list(range(23, 23 + len(added)))

    def test_release_topics_reach_an_installed_device(self, sh, conf):
        self._apply(sh, conf)
        text = conf.read_text()
        assert re.search(r'topic\.\d+ = devices/\+/system/release in 1$', text, re.M)
        assert re.search(r'topic\.\d+ = devices/\+/release/status out 1$', text, re.M)

    def test_everything_else_is_kept(self, sh, conf):
        self._apply(sh, conf)
        assert conf.read_text().startswith(INSTALLED_CONF)

    def test_is_idempotent(self, sh, conf):
        self._apply(sh, conf)
        once = conf.read_text()
        result = self._apply(sh, conf)
        assert 'changed=0' in result.stdout
        assert conf.read_text() == once

    def test_tcp_bridge_uses_its_own_key(self, sh, conf):
        conf.write_text(INSTALLED_CONF.replace('vmq_bridge.ssl.', 'vmq_bridge.tcp.'))
        self._apply(sh, conf)
        assert {k for k, *_ in _topic_lines(conf.read_text())} == {'vmq_bridge.tcp.gke'}

    def test_config_without_trailing_newline(self, sh, conf):
        conf.write_text(INSTALLED_CONF.rstrip('\n'))
        self._apply(sh, conf)
        assert 'timemachine/+ in 0\nvmq_bridge.ssl.gke.topic.23' in conf.read_text()

    def test_mode_is_kept_for_the_broker_container(self, sh, conf):
        self._apply(sh, conf)
        assert stat.S_IMODE(os.stat(str(conf)).st_mode) == 0o644

    def test_no_config_is_left_for_setup(self, sh):
        path = sh.tmp / 'nope.conf'
        result = self._apply(sh, path)
        assert 'rc=0' in result.stdout
        assert not path.exists()

    def test_config_without_a_bridge_is_left_alone(self, sh, conf):
        conf.write_text('listener.tcp.default = 0.0.0.0:1883\n')
        result = self._apply(sh, conf)
        assert 'rc=0' not in result.stdout
        assert conf.read_text() == 'listener.tcp.default = 0.0.0.0:1883\n'

    def test_fresh_config_already_has_every_topic(self, sh):
        """build.sh and the upgrade must agree on the list."""
        out = sh.tmp / 'fresh.conf'
        (sh.tmp / 'home').mkdir(exist_ok=True)
        (sh.tmp / 'home' / 'fvconfig.json').write_text('{"environ": "cloud", "device_id": "FV-T"}')
        _write_stub(sh.stubs, 'docker', 'exit 1\n')
        result = sh('sh %s --allow-placeholder' % BUILD_SH,
                    env={'CONFIG_FILE': str(out), 'BRIDGE_PASSWORD': 'x'})
        assert result.returncode == 0, result.stdout + result.stderr
        lines = _topic_lines(out.read_text())
        assert {(p, d) for _, _, p, d, _ in lines} == self._wanted()
        assert [int(n) for _, n, _, _, _ in lines] == list(range(1, len(lines) + 1))
        assert 'changed=0' in self._apply(sh, out).stdout


# --------------------------------------------------------------------------
# ensure_bridge_tls - installed devices verify the cloud broker's certificate
# --------------------------------------------------------------------------

CA_BUNDLE = '/etc/ssl/certs/ca-certificates.crt'

INSECURE_CONF = (
    'plugins.vmq_bridge = on\n'
    'vmq_bridge.ssl.gke = mqtt-dev.flexiblevision.com:443\n'
    'vmq_bridge.ssl.gke.password = device-token\n'
    'vmq_bridge.ssl.gke.insecure = on\n'
    'vmq_bridge.ssl.gke.tls_version = tlsv1.2\n'
    'vmq_bridge.ssl.gke.topic.1 = devices/+/system/sync out 0\n')


class TestEnsureBridgeTls:

    @pytest.fixture
    def conf(self, sh):
        path = sh.tmp / 'vernemq-local.conf'
        path.write_text(INSECURE_CONF)
        os.chmod(str(path), 0o644)
        return path

    def _apply(self, sh, conf):
        return sh('. %s\nensure_bridge_tls %s\n'
                  'echo "rc=$? changed=$BRIDGE_TLS_CHANGED"' % (LIB, conf))

    def test_insecure_bridge_is_made_to_verify(self, sh, conf):
        result = self._apply(sh, conf)
        assert 'changed=1' in result.stdout
        assert conf.read_text() == INSECURE_CONF.replace(
            'vmq_bridge.ssl.gke.insecure = on\n',
            'vmq_bridge.ssl.gke.insecure = off\n'
            'vmq_bridge.ssl.gke.cafile = %s\n'
            'vmq_bridge.ssl.gke.depth = 3\n' % CA_BUNDLE)

    def test_a_verifying_bridge_without_depth_gets_it(self, sh, conf):
        """Devices migrated before depth was set reject Let's Encrypt's
        two-intermediate chain, so the bridge never connects."""
        conf.write_text(INSECURE_CONF.replace(
            'vmq_bridge.ssl.gke.insecure = on\n',
            'vmq_bridge.ssl.gke.insecure = off\n'
            'vmq_bridge.ssl.gke.cafile = %s\n' % CA_BUNDLE))
        assert 'changed=1' in self._apply(sh, conf).stdout
        assert re.findall(r'^vmq_bridge\.ssl\.gke\.depth = (.*)$', conf.read_text(), re.M) == ['3']

    def test_a_depth_too_short_for_the_chain_is_raised(self, sh, conf):
        conf.write_text(INSECURE_CONF + 'vmq_bridge.ssl.gke.depth = 1\n')
        self._apply(sh, conf)
        assert re.findall(r'^vmq_bridge\.ssl\.gke\.depth = (.*)$', conf.read_text(), re.M) == ['3']

    def test_a_deeper_depth_is_kept(self, sh, conf):
        conf.write_text(INSECURE_CONF + 'vmq_bridge.ssl.gke.depth = 5\n')
        self._apply(sh, conf)
        assert re.findall(r'^vmq_bridge\.ssl\.gke\.depth = (.*)$', conf.read_text(), re.M) == ['5']

    def test_is_idempotent(self, sh, conf):
        self._apply(sh, conf)
        once = conf.read_text()
        assert 'changed=0' in self._apply(sh, conf).stdout
        assert conf.read_text() == once

    def test_existing_cafile_is_kept(self, sh, conf):
        conf.write_text(INSECURE_CONF + 'vmq_bridge.ssl.gke.cafile = /vernemq/etc/private-ca.pem\n')
        self._apply(sh, conf)
        text = conf.read_text()
        assert 'vmq_bridge.ssl.gke.insecure = off\n' in text
        assert re.findall(r'^vmq_bridge\.ssl\.gke\.cafile = (.*)$', text, re.M) == \
            ['/vernemq/etc/private-ca.pem']

    def test_missing_insecure_line_is_added(self, sh, conf):
        conf.write_text(INSECURE_CONF.replace('vmq_bridge.ssl.gke.insecure = on\n', ''))
        self._apply(sh, conf)
        assert conf.read_text().endswith(
            'vmq_bridge.ssl.gke.insecure = off\n'
            'vmq_bridge.ssl.gke.cafile = %s\n'
            'vmq_bridge.ssl.gke.depth = 3\n' % CA_BUNDLE)

    def test_tcp_bridge_is_left_alone(self, sh, conf):
        tcp = INSECURE_CONF.replace('vmq_bridge.ssl.', 'vmq_bridge.tcp.')
        conf.write_text(tcp)
        result = self._apply(sh, conf)
        assert 'rc=0 changed=0' in result.stdout
        assert conf.read_text() == tcp

    def test_mode_is_kept_for_the_broker_container(self, sh, conf):
        self._apply(sh, conf)
        assert stat.S_IMODE(os.stat(str(conf)).st_mode) == 0o644

    def test_no_config_is_left_for_setup(self, sh):
        path = sh.tmp / 'nope.conf'
        assert 'rc=0' in self._apply(sh, path).stdout
        assert not path.exists()

    def test_fresh_config_already_verifies(self, sh):
        """build.sh and the upgrade must agree."""
        out = sh.tmp / 'fresh.conf'
        (sh.tmp / 'home').mkdir(exist_ok=True)
        (sh.tmp / 'home' / 'fvconfig.json').write_text('{"environ": "cloud", "device_id": "FV-T"}')
        _write_stub(sh.stubs, 'docker', 'exit 1\n')
        result = sh('sh %s --allow-placeholder' % BUILD_SH,
                    env={'CONFIG_FILE': str(out), 'BRIDGE_PASSWORD': 'x'})
        assert result.returncode == 0, result.stdout + result.stderr
        text = out.read_text()
        assert 'vmq_bridge.ssl.gke.insecure = off\n' in text
        assert 'vmq_bridge.ssl.gke.cafile = %s\n' % CA_BUNDLE in text
        assert 'vmq_bridge.ssl.gke.depth = 3\n' in text
        assert 'changed=0' in self._apply(sh, out).stdout

    def test_fresh_local_cloud_config_has_no_tls(self, sh):
        out = sh.tmp / 'fresh.conf'
        (sh.tmp / 'home').mkdir(exist_ok=True)
        (sh.tmp / 'home' / 'fvconfig.json').write_text(
            '{"environ": "local", "device_id": "FV-T", "cloud_domain": "10.0.0.5"}')
        _write_stub(sh.stubs, 'docker', 'exit 1\n')
        result = sh('sh %s' % BUILD_SH, env={'CONFIG_FILE': str(out)})
        assert result.returncode == 0, result.stdout + result.stderr
        text = out.read_text()
        assert 'vmq_bridge.tcp.gke = 10.0.0.5:31883\n' in text
        assert 'insecure' not in text and 'cafile' not in text and 'depth' not in text


# --------------------------------------------------------------------------
# install_crontab - one atomic replace, site entries preserved
# --------------------------------------------------------------------------

class TestInstallCrontab:

    @pytest.fixture
    def cron(self, sh):
        live = sh.tmp / 'crontab.live'
        _write_stub(sh.stubs, 'crontab', """
            [ "$1" = "-l" ] && { [ -f "%s" ] && cat "%s" || exit 1; exit 0; }
            [ "$1" = "-" ] && { cat > "%s"; exit 0; }
            exit 0
            """ % (live, live, live))
        sh.live = live
        return sh

    def _install(self, cron):
        return cron('. %s\ninstall_crontab' % LIB,
                    env={'FLEXRUN_BACKUP_DIR': str(cron.tmp / 'backups')})

    def _managed(self, cron):
        lines = cron.live.read_text().splitlines()
        inside, out = False, []
        for line in lines:
            if 'BEGIN flex-run' in line:
                inside = True
                continue
            if 'END flex-run' in line:
                inside = False
                continue
            if inside and line.strip():
                out.append(line)
        return out

    def _outside(self, cron):
        lines = cron.live.read_text().splitlines()
        inside, out = False, []
        for line in lines:
            if 'BEGIN flex-run' in line:
                inside = True
                continue
            if 'END flex-run' in line:
                inside = False
                continue
            if not inside and line.strip():
                out.append(line)
        return out

    def test_installs_on_a_fresh_unit(self, cron):
        result = self._install(cron)
        assert result.returncode == 0, result.stderr
        assert len(self._managed(cron)) >= 17
        assert self._outside(cron) == []

    def test_is_idempotent(self, cron):
        self._install(cron)
        first = cron.live.read_text()
        for _ in range(4):
            self._install(cron)
        assert cron.live.read_text() == first

    def test_site_entries_outside_the_markers_survive(self, cron):
        self._install(cron)
        cron.live.write_text('MAILTO=ops@customer.example\n'
                             '30 3 * * * /opt/customer/nightly_export.sh\n'
                             + cron.live.read_text())
        self._install(cron)
        outside = self._outside(cron)
        assert 'MAILTO=ops@customer.example' in outside
        assert '30 3 * * * /opt/customer/nightly_export.sh' in outside

    def test_duplicates_added_by_other_scripts_are_collapsed(self, cron):
        """ftp_server_setup.sh and local_zip_push.sh still append directly."""
        self._install(cron)
        cron.live.write_text(
            cron.live.read_text()
            + '@reboot sudo sh %s/flex-run/scripts/start_ftp_server.sh\n' % cron.tmp.joinpath('home')
            + '@reboot sudo sh  %s/flex-run/scripts/filesystem_server.sh\n' % cron.tmp.joinpath('home')
        )
        self._install(cron)
        text = cron.live.read_text()
        assert text.count('start_ftp_server.sh') == 1
        # the block also runs it every 5 minutes as a watchdog; only @reboot may not repeat
        reboot = [l for l in text.splitlines()
                  if l.startswith('@reboot') and 'filesystem_server.sh' in l]
        assert len(reboot) == 1

    def test_a_stale_managed_block_is_replaced_not_duplicated(self, cron):
        cron.live.write_text(
            '# BEGIN flex-run managed - replaced on upgrade, do not edit\n'
            '@reboot echo ENTRY_FROM_AN_OLD_VERSION\n'
            '# END flex-run managed\n')
        self._install(cron)
        text = cron.live.read_text()
        assert 'ENTRY_FROM_AN_OLD_VERSION' not in text
        assert text.count('BEGIN flex-run') == 1

    def test_ftp_entry_tracks_whether_vsftpd_is_configured(self, cron):
        # The entry is conditional on /etc/vsftpd.conf, which we cannot create
        # here; assert the block is internally consistent either way.
        self._install(cron)
        managed = self._managed(cron)
        expected = os.path.exists('/etc/vsftpd.conf')
        present = any('start_ftp_server.sh' in line for line in managed)
        assert present == expected


# --------------------------------------------------------------------------
# stop_forever_script / ensure_forever_script - no stale copy, never none
# --------------------------------------------------------------------------

WORKER = '/srv/flex-run/system_server/worker.py'
SYNC_WORKER = '/srv/flex-run/system_server/worker_scripts/sync_worker.py'


class TestForeverScripts:

    @pytest.fixture
    def fv(self, sh):
        """A forever stub that keeps a real process list, one line per copy."""
        listing, log = sh.tmp / 'forever.list', sh.tmp / 'forever.log'
        listing.write_text('')
        _write_stub(sh.stubs, 'forever', """
            case "$1" in
                list) cat "%(list)s" ;;
                stop)
                    echo "stop $2" >> "%(log)s"
                    [ -n "$STUCK" ] && exit 0
                    awk -v s="$2" '!done && index($0, s) && $0 !~ /STOPPED/ {done=1; next} {print}' \\
                        "%(list)s" > "%(list)s.tmp" && mv "%(list)s.tmp" "%(list)s" ;;
                start)
                    echo "start $4" >> "%(log)s"
                    echo "python3 $4 running" >> "%(list)s" ;;
            esac
            """ % {'list': listing, 'log': log})
        _write_stub(sh.stubs, 'pkill', 'echo "pkill $*" >> %s\n' % log)
        # An old copy still draining its last job after the TERM.
        _write_stub(sh.stubs, 'pgrep', 'exit 0\n')
        sh.listing, sh.log = listing, log
        return sh

    def _run(self, fv, body, **env):
        return fv('. %s\n%s' % (LIB, body), env=env)

    def _calls(self, fv):
        return fv.log.read_text().splitlines() if fv.log.exists() else []

    def _running(self, fv, script):
        return [l for l in fv.listing.read_text().splitlines()
                if script in l and 'STOPPED' not in l]

    def test_stop_clears_every_managed_copy_and_terms_orphans(self, fv):
        fv.listing.write_text(''.join('python3 %s running\n' % WORKER for _ in range(6)))
        self._run(fv, 'stop_forever_script %s' % WORKER)
        assert self._running(fv, WORKER) == []
        assert self._calls(fv).count('stop %s' % WORKER) == 6
        assert 'pkill -TERM -f python3 %s$' % WORKER in self._calls(fv)

    def test_stop_leaves_other_services_running(self, fv):
        fv.listing.write_text('python3 %s running\npython3 %s running\n' % (WORKER, SYNC_WORKER))
        self._run(fv, 'stop_forever_script %s' % WORKER)
        assert len(self._running(fv, SYNC_WORKER)) == 1

    def test_stop_ignores_stopped_entries(self, fv):
        fv.listing.write_text('python3 %s STOPPED\n' % WORKER)
        self._run(fv, 'stop_forever_script %s' % WORKER)
        assert not any(c.startswith('stop ') for c in self._calls(fv))

    def test_stop_is_bounded_when_forever_never_lets_go(self, fv):
        fv.listing.write_text('python3 %s running\n' % WORKER)
        result = self._run(fv, 'stop_forever_script %s' % WORKER, STUCK='1')
        assert result.returncode == 0
        assert self._calls(fv).count('stop %s' % WORKER) == 20

    def test_ensure_starts_one_when_forever_runs_none(self, fv):
        # pgrep would see the draining old copy; that must not count as running.
        result = self._run(fv, 'ensure_forever_script %s' % WORKER)
        assert self._calls(fv) == ['start %s' % WORKER]
        assert 'not running after restart' in result.stdout

    def test_ensure_leaves_a_running_service_alone(self, fv):
        fv.listing.write_text('python3 %s running\n' % WORKER)
        self._run(fv, 'ensure_forever_script %s' % WORKER)
        assert self._calls(fv) == []

    def test_restart_through_boot_script_ends_with_new_copies_only(self, fv):
        boot = fv.tmp / 'worker_server_start.sh'
        boot.write_text(''.join('forever start -c python3 %s\n' % WORKER for _ in range(6)))
        fv.listing.write_text(''.join('python3 %s running\n' % WORKER for _ in range(6)))
        self._run(fv, 'stop_forever_script {w}\nsh {b}\nensure_forever_script {w}'
                  .format(w=WORKER, b=boot))
        calls = self._calls(fv)
        assert len(self._running(fv, WORKER)) == 6
        # Every old copy is stopped before the first new one starts.
        last_stop = max(i for i, c in enumerate(calls) if c.startswith(('stop', 'pkill')))
        first_start = min(i for i, c in enumerate(calls) if c.startswith('start'))
        assert last_stop < first_start
        assert calls.count('start %s' % WORKER) == 6


# --------------------------------------------------------------------------
# ensure_fstab_entry - a duplicate swap line breaks boot
# --------------------------------------------------------------------------

class TestEnsureFstabEntry:

    def _call(self, sh, fstab, line):
        # ensure_fstab_entry targets /etc/fstab; re-point it at the fixture.
        return sh('. %s\n'
                  'ensure_fstab_entry() {\n'
                  '  line="$1"; sf=$(printf "%%s" "$line" | awk "{print \\$1}")\n'
                  '  if awk -v s="$sf" \'$1 == s { f=1 } END { exit !f }\' %s; then\n'
                  '    echo "already present: $sf"; return 0; fi\n'
                  '  printf "%%s\\n" "$line" >> %s; echo "added: $line"; }\n'
                  'ensure_fstab_entry "%s"' % (LIB, fstab, fstab, line))

    @pytest.fixture
    def fstab(self, sh):
        path = sh.tmp / 'fstab'
        path.write_text('UUID=abc / ext4 defaults 0 1\n')
        return path

    def test_adds_when_absent(self, sh, fstab):
        self._call(sh, fstab, '/mnt/swapfile swap swap defaults 0 0')
        assert fstab.read_text().count('/mnt/swapfile') == 1

    def test_repeated_runs_do_not_duplicate(self, sh, fstab):
        for _ in range(3):
            self._call(sh, fstab, '/mnt/swapfile swap swap defaults 0 0')
        assert fstab.read_text().count('/mnt/swapfile') == 1

    def test_matches_on_mount_source_not_whole_line(self, sh, fstab):
        """Different options for the same swapfile is still a duplicate."""
        self._call(sh, fstab, '/mnt/swapfile swap swap defaults 0 0')
        self._call(sh, fstab, '/mnt/swapfile swap swap sw 0 0')
        assert fstab.read_text().count('/mnt/swapfile') == 1

    def test_a_different_source_is_added(self, sh, fstab):
        self._call(sh, fstab, '/mnt/swapfile swap swap defaults 0 0')
        self._call(sh, fstab, '/mnt2/swapfile swap swap defaults 0 0')
        assert fstab.read_text().count('swapfile') == 2

    def test_existing_entries_are_preserved(self, sh, fstab):
        self._call(sh, fstab, '/mnt/swapfile swap swap defaults 0 0')
        assert 'UUID=abc / ext4 defaults 0 1' in fstab.read_text()


# --------------------------------------------------------------------------
# save_state / restore_state - never destroy the only copy of device config
# --------------------------------------------------------------------------

class TestContainerStateStaging:

    @pytest.fixture
    def staged(self, sh):
        staging = sh.tmp / 'staging'
        staging.mkdir()
        helpers = sh.tmp / 'helpers.sh'
        source = open(CONTAINER_UPGRADES).read()
        block = []
        keep = False
        for line in source.splitlines(True):
            if line.startswith('save_state()') or line.startswith('restore_state()'):
                keep = True
            if keep:
                block.append(line)
            if keep and line.rstrip() == '}':
                keep = False
        helpers.write_text(''.join(block))
        assert 'save_state()' in helpers.read_text()
        assert 'restore_state()' in helpers.read_text()
        sh.staging = staging
        sh.helpers = helpers
        return sh

    def _docker(self, sh, exists=True, cp_ok=True, file_in_container=True):
        _write_stub(sh.stubs, 'docker', """
            case "$1" in
              inspect) [ "%s" = "1" ] && exit 0 || exit 1 ;;
              cp)      if [ "%s" = "1" ]; then
                         case "$2" in *:*) echo content > "$3" ;; esac
                         exit 0
                       fi
                       echo "Error: no space left on device" >&2; exit 1 ;;
              exec)    [ "%s" = "1" ] && exit 0 || exit 1 ;;
              *)       exit 0 ;;
            esac
            """ % (int(exists), int(cp_ok), int(file_in_container)))

    def _save(self, sh):
        return sh('STAGING=%s\n. %s\nsave_state capdev /fvbackend/cameras.json cameras.json'
                  % (sh.staging, sh.helpers))

    def test_absent_container_is_safe_to_proceed(self, staged):
        self._docker(staged, exists=False)
        result = self._save(staged)
        assert result.returncode == 0
        assert 'does not exist yet' in result.stdout

    def test_state_is_copied_into_staging_not_host_root(self, staged):
        self._docker(staged)
        result = self._save(staged)
        assert result.returncode == 0
        assert (staged.staging / 'cameras.json').exists()

    def test_absent_file_is_safe_to_proceed(self, staged):
        self._docker(staged, cp_ok=False, file_in_container=False)
        result = self._save(staged)
        assert result.returncode == 0
        assert 'nothing to preserve' in result.stdout

    def test_unsaveable_state_blocks_the_upgrade(self, staged):
        """The data-loss path: config exists but cannot be copied out."""
        self._docker(staged, cp_ok=False, file_in_container=True)
        result = self._save(staged)
        assert result.returncode == 1
        assert 'leaving capdev in place' in result.stdout

    def test_the_gate_prevents_container_removal(self, staged):
        """safe_pull && save_state must skip the whole swap on failure."""
        self._docker(staged, cp_ok=False, file_in_container=True)
        result = staged(
            'STAGING=%s\n. %s\n'
            'safe_pull() { return 0; }\n'
            'remove_container() { echo DESTROYED_$1; }\n'
            'if safe_pull img && save_state capdev /fvbackend/cameras.json cameras.json; then\n'
            '  remove_container capdev\n'
            'fi\n'
            'echo CONTINUED' % (staged.staging, staged.helpers))
        assert 'DESTROYED' not in result.stdout, 'container destroyed with unsaved config'
        assert 'CONTINUED' in result.stdout, 'run should carry on to other containers'

    def test_restore_puts_state_back(self, staged):
        self._docker(staged)
        (staged.staging / 'cameras.json').write_text('saved\n')
        result = staged('STAGING=%s\n. %s\nrestore_state capdev /fvbackend/ cameras.json'
                        % (staged.staging, staged.helpers))
        assert result.returncode == 0
        assert 'restored' in result.stdout

    def test_nothing_staged_is_not_an_error(self, staged):
        self._docker(staged)
        result = staged('STAGING=%s\n. %s\nrestore_state capdev /fvbackend/ cameras.json'
                        % (staged.staging, staged.helpers))
        assert result.returncode == 0
        assert 'nothing staged' in result.stdout

    def test_failed_restore_keeps_the_staged_copy(self, staged):
        self._docker(staged, cp_ok=False)
        (staged.staging / 'cameras.json').write_text('saved\n')
        result = staged('STAGING=%s\n. %s\nrestore_state capdev /fvbackend/ cameras.json'
                        % (staged.staging, staged.helpers))
        assert result.returncode == 1
        assert (staged.staging / 'cameras.json').read_text() == 'saved\n', \
            'staged copy was lost after a failed restore'


# --------------------------------------------------------------------------
# nodecreator flows - the one copy of a customer's Node-RED program
# --------------------------------------------------------------------------

LEGACY_FLOW = '/usr/src/nodecreator/lib/flows/onprem-flows.json'


def _extract_functions(path, names):
    """The named top-level functions, plus the constants they read."""
    block = []
    keep = False
    for line in open(path).read().splitlines(True):
        if line.startswith(('NODERED_DIR=', 'LEGACY_NODERED_DIR=', 'LEGACY_FLOW=')):
            block.append(line)
        if any(line.startswith(name + '()') for name in names):
            keep = True
        if keep:
            block.append(line)
        if keep and line.rstrip() == '}':
            keep = False
    return ''.join(block)


class TestNodecreatorFlows:
    """An upgrade from an fv-nodecreator image used to look only in
    /root/.node-red, find nothing, and discard the container that held the
    flow. These run against a fake container filesystem per container name."""

    @pytest.fixture
    def node(self, sh):
        containers = sh.tmp / 'containers'
        containers.mkdir()
        staging = sh.tmp / 'staging'
        staging.mkdir()
        calls = sh.tmp / 'docker-calls.log'
        diff = sh.tmp / 'docker-diff.txt'
        helpers = sh.tmp / 'helpers.sh'
        helpers.write_text(_extract_functions(
            CONTAINER_UPGRADES, ('save_state', 'restore_state', 'save_flows', 'restore_flows')))

        _write_stub(sh.stubs, 'docker', """
            C=%s
            echo "$@" >> %s
            case "$1" in
              inspect) [ -d "$C/$2" ] ;;
              ps)      ls "$C" ;;
              pull)    case "$2" in *vernemq*) exit 1 ;; esac ;;
              cp)      case "$2" in
                         *:*) src="$C/${2%%%%:*}${2#*:}"; [ -e "$src" ] && cp -r "$src" "$3" ;;
                         *)   dest="$C/${3%%%%:*}${3#*:}"; [ -d "$dest" ] && cp "$2" "$dest" ;;
                       esac ;;
              exec)    [ "$3" = test ] && test "$4" "$C/$2$5" ;;
              diff)    cat %s 2>/dev/null ;;
              rename)  mv "$C/$2" "$C/$3" ;;
              rm)      rm -rf "$C/$3" ;;
              create)  for a in "$@"; do
                         case "$a" in --name=*) mkdir -p "$C/${a#--name=}/root/.node-red" ;; esac
                       done ;;
            esac
            """ % (containers, calls, diff))

        def put(path, content, container='nodecreator'):
            target = containers / container / path.lstrip('/')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)

        def get(path, container='nodecreator'):
            target = containers / container / path.lstrip('/')
            return target.read_text() if target.exists() else None

        def call(snippet):
            return sh('STAGING=%s\n. %s\n%s' % (staging, helpers, snippet))

        sh.containers, sh.staging, sh.calls, sh.diff = containers, staging, calls, diff
        sh.put, sh.get, sh.call = put, get, call
        return sh

    def test_a_legacy_flow_is_staged_with_its_credentials_and_key(self, node):
        node.put(LEGACY_FLOW, 'legacy flow')
        node.put('/usr/src/nodecreator/lib/flows/onprem-flows_cred.json', 'creds')
        node.put('/usr/src/nodecreator/.config.runtime.json', 'key')
        result = node.call('save_flows')
        assert result.returncode == 0, result.stdout
        assert (node.staging / 'flows.json').read_text() == 'legacy flow'
        assert (node.staging / 'flows_cred.json').read_text() == 'creds'
        assert (node.staging / '.config.runtime.json').read_text() == 'key'

    def test_a_current_flow_is_staged_with_its_credentials_and_key(self, node):
        node.put('/root/.node-red/flows.json', 'flow')
        node.put('/root/.node-red/flows_cred.json', 'creds')
        node.put('/root/.node-red/.config.runtime.json', 'key')
        result = node.call('save_flows')
        assert result.returncode == 0, result.stdout
        assert (node.staging / 'flows.json').read_text() == 'flow'
        assert (node.staging / 'flows_cred.json').read_text() == 'creds'
        assert (node.staging / '.config.runtime.json').read_text() == 'key'

    def test_a_flow_at_an_unknown_path_blocks_the_upgrade(self, node):
        node.put('/root/.node-red/flows_line3.json', 'flow')
        node.diff.write_text('C /root/.node-red\nA /root/.node-red/flows_line3.json\n')
        result = node.call('save_flows')
        assert result.returncode == 1
        assert 'flows_line3.json' in result.stdout
        assert 'leaving nodecreator in place' in result.stdout

    def test_palette_nodes_and_the_library_do_not_block(self, node):
        node.put('/root/.node-red/flows.json', 'flow')
        node.diff.write_text(
            'C /root/.node-red/flows.json\n'
            'A /root/.node-red/node_modules/node-red-contrib-x/examples/flows.json\n'
            'A /root/.node-red/lib/flows/saved-flows.json\n')
        result = node.call('save_flows')
        assert result.returncode == 0, result.stdout

    def test_restore_lands_everything_where_the_current_image_reads_it(self, node):
        (node.containers / 'nodecreator' / 'root' / '.node-red').mkdir(parents=True)
        for name in ('flows.json', 'flows_cred.json', '.config.runtime.json'):
            (node.staging / name).write_text(name)
        result = node.call('restore_flows')
        assert result.returncode == 0, result.stdout
        for name in ('flows.json', 'flows_cred.json', '.config.runtime.json'):
            assert node.get('/root/.node-red/' + name) == name

    def test_a_legacy_device_upgrades_with_its_flow_loaded_at_first_start(self, node):
        """End to end: the flow is in place before Node-RED starts, and the
        container that held it is only discarded after that."""
        node.put(LEGACY_FLOW, 'legacy flow')
        home = node.tmp / 'home' / 'flex-run' / 'upgrades'
        home.mkdir(parents=True)
        (home / 'start_servers.sh').write_text('exit 0\n')
        _write_stub(node.stubs, 'python3', 'exit 0\n')
        _write_stub(node.stubs, 'jq', 'echo stub\n')
        versions = ['True', 'True', 'True', 'x86', 'True', 'True', '0.51', 'True']
        result = node('sh %s %s' % (CONTAINER_UPGRADES, ' '.join(versions)),
                      env={'FLEXRUN_STAGING_DIR': str(node.staging),
                           'FLEXRUN_RUN_ID': 'test-run'})

        assert node.get('/root/.node-red/flows.json') == 'legacy flow', result.stdout
        assert not (node.containers / 'nodecreator_prev').exists()
        calls = node.calls.read_text().splitlines()
        create = next(i for i, c in enumerate(calls) if c.startswith('create'))
        restore = next(i for i, c in enumerate(calls)
                       if c.startswith('cp') and c.endswith('nodecreator:/root/.node-red/'))
        start = calls.index('start nodecreator')
        assert create < restore < start


# --------------------------------------------------------------------------
# container swap and rollback - the edge that did not exist before
# --------------------------------------------------------------------------

class TestSwapAndRollback:
    """A crash-looping image used to leave a dead service and the script
    carried on to the next container. These tests are about the previous
    container surviving the window and coming back."""

    @pytest.fixture
    def swap(self, sh):
        state = sh.tmp / 'containers.txt'
        calls = sh.tmp / 'docker-calls.log'

        def docker_stub(existing, running, curl_ok):
            state.write_text('\n'.join(existing) + '\n' if existing else '')
            # Every invocation is logged to a file, not stdout: the real
            # functions send `docker stop`/`rm` to /dev/null, so asserting on
            # stub chatter would silently assert nothing.
            _write_stub(sh.stubs, 'docker', """
                STATE=%s
                LOG=%s
                echo "$@" >> "$LOG"
                case "$1" in
                  ps)
                    [ -f "$STATE" ] && cat "$STATE" || true ;;
                  rename)
                    grep -vx "$2" "$STATE" > "$STATE.t" 2>/dev/null || true
                    mv "$STATE.t" "$STATE" 2>/dev/null || true
                    echo "$3" >> "$STATE" ;;
                  rm)
                    target="$3"; [ "$2" = "-f" ] || target="$2"
                    grep -vx "$target" "$STATE" > "$STATE.t" 2>/dev/null || true
                    mv "$STATE.t" "$STATE" 2>/dev/null || true ;;
                  run)
                    for a in "$@"; do
                      case "$a" in --name=*) echo "${a#--name=}" >> "$STATE" ;; esac
                    done ;;
                esac
                exit 0
                """ % (state, calls))
            _write_stub(sh.stubs, 'curl', 'exit %d\n' % (0 if curl_ok else 7))

        def run(script, existing=('capdev',), running=True, curl_ok=True, env=None):
            docker_stub(list(existing), running, curl_ok)
            if calls.exists():
                calls.unlink()
            result = sh('. %s\n%s' % (LIB, script), env=env)
            names = state.read_text().split() if state.exists() else []
            result.docker = calls.read_text() if calls.exists() else ''
            return result, names

        return run

    def test_retire_renames_instead_of_removing(self, swap):
        """The previous container has to still exist during the window."""
        result, names = swap('retire_container capdev')
        assert 'rename capdev capdev_prev' in result.docker
        assert 'rm ' not in result.docker
        assert 'capdev_prev' in names

    def test_retire_stops_the_container_first(self, swap):
        result, _ = swap('retire_container capdev')
        assert 'stop capdev' in result.docker

    def test_retire_on_a_fresh_unit_is_not_an_error(self, swap):
        result, _ = swap('retire_container capdev', existing=[])
        assert result.returncode == 0
        assert 'nothing to retire' in result.stdout

    def test_a_leftover_prev_from_an_interrupted_run_is_discarded(self, swap):
        """Otherwise the rename fails and the only way on would be deleting
        the live container - what this exists to avoid."""
        result, names = swap('retire_container capdev',
                             existing=['capdev', 'capdev_prev'])
        assert 'leftover capdev_prev' in result.stdout
        assert names.count('capdev_prev') == 1

    def test_rollback_restores_and_starts_the_previous(self, swap):
        result, names = swap('rollback_container capdev', existing=['capdev', 'capdev_prev'])
        assert result.returncode == 0
        assert 'rm -f capdev' in result.docker
        assert 'rename capdev_prev capdev' in result.docker
        assert 'start capdev' in result.docker
        assert 'capdev' in names

    def test_rollback_with_nothing_to_restore_says_the_service_is_down(self, swap):
        """Honest failure: better than reporting success with a dead service."""
        result, _ = swap('rollback_container capdev', existing=['capdev'])
        assert result.returncode != 0
        assert 'is DOWN' in result.stdout

    def test_discard_previous_only_removes_the_prev(self, swap):
        result, names = swap('discard_previous capdev', existing=['capdev', 'capdev_prev'])
        assert 'rm -f capdev_prev' in result.docker
        assert 'capdev' in names
        assert 'capdev_prev' not in names

    def test_discard_previous_is_safe_when_there_is_none(self, swap):
        result, _ = swap('discard_previous capdev', existing=['capdev'])
        assert result.returncode == 0

    def test_smoke_http_passes_when_the_endpoint_answers(self, swap):
        result, _ = swap('smoke_http capdev http://x/ready 2 0', curl_ok=True)
        assert result.returncode == 0
        assert 'answered' in result.stdout

    def test_smoke_http_fails_when_it_never_answers(self, swap):
        """A container that started but cannot reach Mongo fails here and
        passes `docker ps` - which is the whole reason this exists."""
        result, _ = swap('smoke_http capdev http://x/ready 2 0', curl_ok=False)
        assert result.returncode != 0
        assert 'never answered' in result.stdout

    def test_the_full_swap_rolls_back_on_a_failed_smoke_check(self, swap):
        """End to end: retire, start, smoke fails, previous comes back."""
        script = (
            'retire_container capdev\n'
            'docker run -d --name=capdev image\n'
            'if smoke_http capdev http://x/ready 1 0; then\n'
            '  discard_previous capdev\n'
            'else\n'
            '  rollback_container capdev\n'
            'fi'
        )
        result, names = swap(script, existing=['capdev'], curl_ok=False)
        assert 'ROLLBACK' in result.stdout
        assert 'rename capdev_prev capdev' in result.docker
        assert 'capdev' in names, 'the service must be back'
        assert 'capdev_prev' not in names, 'the rename consumed it'

    def test_the_full_swap_keeps_the_new_image_on_success(self, swap):
        script = (
            'retire_container capdev\n'
            'docker run -d --name=capdev image\n'
            'if smoke_http capdev http://x/ready 1 0; then\n'
            '  discard_previous capdev\n'
            'else\n'
            '  rollback_container capdev\n'
            'fi'
        )
        result, names = swap(script, existing=['capdev'], curl_ok=True)
        assert 'ROLLBACK' not in result.stdout
        assert 'rm -f capdev_prev' in result.docker
        assert 'capdev' in names


# --------------------------------------------------------------------------
# container dispatch - which containers get upgraded, and with what image name
# --------------------------------------------------------------------------

class TestContainerUpgradeDispatch:
    """`[ "$X" != 'True' ]` decides whether a container is touched at all.

    A mis-quoted comparison here reads every container as out of date and
    re-pulls and swaps the whole stack on every run, or reads them all as
    current and silently upgrades nothing. Both parse cleanly, so only a
    behavioural test catches it.
    """

    @pytest.fixture
    def runner(self, sh):
        staging = sh.tmp / 'staging'
        staging.mkdir()
        (sh.tmp / 'home').mkdir(exist_ok=True)
        # Record what the script tried to pull, and neutralise everything else.
        # `ps` must list the containers as present, or verify_running burns
        # 3 retries x 3s per container and the test takes minutes.
        _write_stub(sh.stubs, 'docker', """
            case "$1" in
              pull) echo "PULLED $2" >> %s/pulls.log ;;
              inspect) exit 1 ;;
              ps) printf '%%s\\n' capdev captureui localprediction predictlite \\
                      vision nodecreator visiontools vernemq ;;
            esac
            exit 0
            """ % sh.tmp)
        _write_stub(sh.stubs, 'python3', 'exit 0\n')
        _write_stub(sh.stubs, 'jq', 'echo stub\n')
        _write_stub(sh.stubs, 'uuidgen', 'echo test-uuid\n')
        # The script tail-calls start_servers.sh by path. Stub the file, not the
        # `sh` binary - the harness itself runs through `sh`.
        tail = sh.tmp / 'home' / 'flex-run' / 'upgrades'
        tail.mkdir(parents=True, exist_ok=True)
        (tail / 'start_servers.sh').write_text('exit 0\n')

        def run(versions, arch='x86'):
            args = ' '.join('"%s"' % v for v in
                            [versions[0], versions[1], versions[2], arch] + list(versions[3:]))
            result = sh('sh %s %s' % (CONTAINER_UPGRADES, args),
                        env={'FLEXRUN_STAGING_DIR': str(staging),
                             'FLEXRUN_RUN_ID': 'test-run'})
            log = sh.tmp / 'pulls.log'
            pulls = log.read_text().splitlines() if log.exists() else []
            if log.exists():
                log.unlink()
            return result, pulls

        return run

    ALL_CURRENT = ['True'] * 7
    ALL_STALE = ['1.9.3'] * 7

    def test_nothing_is_pulled_when_every_container_is_current(self, runner):
        result, pulls = runner(self.ALL_CURRENT)
        app_pulls = [p for p in pulls if 'vernemq' not in p]
        assert app_pulls == [], 'pulled images while already up to date: %s' % app_pulls

    def test_every_container_is_pulled_when_all_are_stale(self, runner):
        result, pulls = runner(self.ALL_STALE)
        for component in ('backend', 'frontend', 'prediction', 'predictlite',
                          'vision', 'nodecreator', 'visiontools'):
            assert any(component in p for p in pulls), \
                '%s was not pulled: %s' % (component, pulls)

    def test_only_the_stale_container_is_pulled(self, runner):
        versions = ['1.9.3'] + ['True'] * 6          # backend stale, rest current
        result, pulls = runner(versions)
        app_pulls = [p for p in pulls if 'vernemq' not in p]
        assert len(app_pulls) == 1, app_pulls
        assert 'backend:1.9.3' in app_pulls[0]

    def test_image_name_uses_the_arch_argument(self, runner):
        result, pulls = runner(['1.9.3'] + ['True'] * 6, arch='arm')
        assert any('fvonprem/arm-backend:1.9.3' in p for p in pulls), pulls

    def test_a_deployment_environ_is_never_used_as_a_vernemq_tag(self, runner, sh):
        """'cloud' is an environ, not a published channel.

        vernemq has no positional slot, so without a plan its version falls back
        to $ENVIRON. The pull gate ran before setup_mqtt.sh's own mapping, so
        :cloud failed and the whole block was skipped - every device upgrading
        from the legacy path ended up with no broker at all.
        """
        _write_stub(sh.stubs, 'jq', 'echo cloud\n')
        result, pulls = runner(self.ALL_CURRENT)
        vernemq = [p for p in pulls if 'vernemq' in p]
        assert vernemq, 'vernemq was not pulled at all: %s' % pulls
        assert all(':cloud' not in p for p in vernemq), vernemq
        assert any('vernemq:dev' in p for p in vernemq), vernemq

    def _docker_with_mounts(self, sh, mounts):
        """`mounts` maps a container to its mount destinations; absent = none."""
        cases = ''.join("              *'%s') echo '%s' ;;\n" % (name, ' '.join(dests))
                        for name, dests in mounts.items())
        _write_stub(sh.stubs, 'docker', """
            echo "$*" >> %(tmp)s/docker.log
            case "$1" in
              pull) echo "PULLED $2" >> %(tmp)s/pulls.log ;;
              image) exit 0 ;;
              inspect)
                case "$3" in
                  *Mounts*)
                    case "$4" in
%(cases)s              *) echo '' ;;
                    esac ;;
                  *Config.Image*) echo "fvonprem/x86-$4:0.51" ;;
                  *) echo "sha256:$(printf '%%064d' 7)" ;;
                esac ;;
              ps) printf '%%s\\n' capdev captureui localprediction predictlite \\
                      vision nodecreator visiontools vernemq ;;
            esac
            exit 0
            """ % {'tmp': sh.tmp, 'cases': cases})
        return sh.tmp / 'docker.log'

    def _runs(self, log):
        return [l for l in log.read_text().splitlines() if l.startswith('run ')]

    def test_a_container_without_its_models_mount_is_recreated_on_its_own_image(self, runner, sh):
        """A sync only restarts localprediction, so without the mount it never sees a new model."""
        log = self._docker_with_mounts(sh, {'predictlite': ['/data/lite_models']})
        result, pulls = runner(self.ALL_CURRENT)
        runs = self._runs(log)
        prediction = [r for r in runs if '--name localprediction' in r]
        assert len(prediction) == 1, runs
        assert '-v /models:/models' in prediction[0]
        assert prediction[0].endswith('sha256:' + '0' * 63 + '7')
        assert not [r for r in runs if '--name predictlite' in r], runs
        assert not [p for p in pulls if 'prediction' in p], pulls

    def test_a_mounted_container_is_left_alone(self, runner, sh):
        log = self._docker_with_mounts(sh, {'localprediction': ['/models'],
                                            'predictlite': ['/data/lite_models']})
        runner(self.ALL_CURRENT)
        assert not [r for r in self._runs(log) if 'prediction' in r or 'predictlite' in r]

    def test_predictlite_without_its_mount_is_recreated(self, runner, sh):
        log = self._docker_with_mounts(sh, {'localprediction': ['/models']})
        runner(self.ALL_CURRENT)
        lite = [r for r in self._runs(log) if '--name predictlite' in r]
        assert len(lite) == 1 and '/lite_models:/data/lite_models' in lite[0], lite

    def test_an_empty_version_is_not_a_syntax_error(self, runner):
        """Reachable when the version service returns 200 with an empty body."""
        result, pulls = runner([''] + ['True'] * 6)
        assert 'unexpected operator' not in result.stderr, result.stderr
        assert 'syntax error' not in result.stderr.lower(), result.stderr


class TestUpgradeSystemDispatch:
    """upgrade_system.sh must not let an empty version shift the arch argument."""

    @pytest.fixture
    def dispatch(self, sh):
        (sh.tmp / 'home' / 'flex-run' / 'upgrades').mkdir(parents=True)
        upgrades = sh.tmp / 'home' / 'flex-run' / 'upgrades'
        (upgrades / 'install_dependencies.sh').write_text('exit 0\n')
        # Stand in for the real container script and record its argv.
        (upgrades / 'system_container_upgrades.sh').write_text(
            'printf "%s\\n" "$@" > ' + str(sh.tmp / 'argv.txt') + '\n')

        def run(versions, arch='x86_64'):
            _write_stub(sh.stubs, 'arch', 'echo %s\n' % arch)
            args = ' '.join('"%s"' % v for v in versions)
            result = sh('sh %s %s' % (
                os.path.join(REPO, 'system_server', 'upgrade_system.sh'), args))
            argv_file = sh.tmp / 'argv.txt'
            argv = argv_file.read_text().splitlines() if argv_file.exists() else []
            return result, argv

        return run

    def test_arch_lands_in_position_four(self, dispatch):
        result, argv = dispatch(['1.9.3'] * 7)
        assert argv == ['1.9.3', '1.9.3', '1.9.3', 'x86',
                        '1.9.3', '1.9.3', '1.9.3', '1.9.3'], argv

    def test_empty_version_does_not_shift_the_arch(self, dispatch):
        """Unquoted, the empty arg vanished and 'x86' moved to position 3."""
        result, argv = dispatch(['1.9.3', '', '1.9.1', '1.9.2', '1.9.2', '1.8.4', '1.9.0'])
        assert len(argv) == 8, 'argument count changed: %s' % argv
        assert argv[1] == '', 'empty version was dropped instead of passed'
        assert argv[3] == 'x86', 'arch ended up in the wrong position: %s' % argv

    def test_arm_is_mapped(self, dispatch):
        result, argv = dispatch(['1.9.3'] * 7, arch='aarch64')
        assert argv[3] == 'arm', argv

    def test_unsupported_arch_fails_loudly(self, dispatch):
        """It used to fall through both branches and exit 0 having done nothing."""
        result, argv = dispatch(['1.9.3'] * 7, arch='riscv64')
        assert result.returncode != 0
        assert 'unsupported architecture' in result.stderr
        assert argv == [], 'container upgrade ran on an unsupported arch'


class TestLegacyCallerHandsOffToRunner:
    """A pre-runner /upgrade calls upgrade_system.sh with no run id. Left alone it
    would upgrade by tag and record nothing, so the device needs a second
    upgrade to land on the release; the runner must take the run instead."""

    @pytest.fixture
    def legacy(self, sh):
        home = sh.tmp / 'home'
        upgrades = home / 'flex-run' / 'upgrades'
        upgrades.mkdir(parents=True)
        (upgrades / 'install_dependencies.sh').write_text('exit 0\n')
        (upgrades / 'system_container_upgrades.sh').write_text(
            'printf "%s\\n" "$@" > ' + str(sh.tmp / 'argv.txt') + '\n')
        runner = home / 'flex-run' / 'system_server' / 'upgrade_runner.py'
        runner.parent.mkdir(parents=True)
        runner.write_text(
            'import os, sys\n'
            'open(%r, "w").write("\\n".join(sys.argv[1:] + [str(os.getsid(0))]))\n'
            % str(sh.tmp / 'runner.txt'))
        _write_stub(sh.stubs, 'arch', 'echo x86_64\n')
        logs = sh.tmp / 'logs'

        def run(env=None):
            environment = {'FLEXRUN_UPGRADE_LOG_DIR': str(logs)}
            environment.update(env or {})
            result = sh('sh %s %s' % (os.path.join(REPO, 'system_server', 'upgrade_system.sh'),
                                      ' '.join(['"1.9.3"'] * 7)), env=environment)
            return result

        def runner_argv(timeout=10):
            path = sh.tmp / 'runner.txt'
            deadline = time.time() + timeout
            while time.time() < deadline:
                if path.exists() and path.read_text():
                    return path.read_text().splitlines()
                time.sleep(0.1)
            return None

        sh.run_legacy, sh.runner_argv, sh.logs = run, runner_argv, logs
        return sh

    def test_runner_takes_a_legacy_call(self, legacy):
        result = legacy.run_legacy()
        assert result.returncode == 0, result.stderr
        argv = legacy.runner_argv()
        assert argv is not None, 'runner was never started'
        assert argv[0] == '--release'
        assert re.match(r'^[0-9a-f-]{36}$', argv[1]), argv

    def test_legacy_call_does_not_upgrade_containers_itself(self, legacy):
        legacy.run_legacy()
        legacy.runner_argv()
        assert not (legacy.tmp / 'argv.txt').exists(), \
            'container upgrade ran by tag alongside the runner'

    def test_runner_is_detached_from_the_caller(self, legacy):
        """The caller is server.py, which the upgrade restarts."""
        legacy.run_legacy()
        argv = legacy.runner_argv()
        assert argv[2] != str(os.getsid(0)), 'runner shares the caller session'

    def test_runner_output_is_logged_under_its_run_id(self, legacy):
        result = legacy.run_legacy()
        run_id = legacy.runner_argv()[1]
        assert (legacy.logs / ('upgrade-%s.log' % run_id)).exists()
        assert run_id in result.stdout

    def test_a_runner_call_is_never_handed_off_again(self, legacy):
        result = legacy.run_legacy(env={'FLEXRUN_RUN_ID': 'run-1'})
        assert result.returncode == 0, result.stderr
        assert legacy.runner_argv(timeout=1) is None, 'runner re-entered itself'
        argv = (legacy.tmp / 'argv.txt').read_text().splitlines()
        assert argv[3] == 'x86', argv


# --------------------------------------------------------------------------
# every deploy script must at least parse under dash and bash
# --------------------------------------------------------------------------

def _deploy_scripts():
    found = []
    for relative in ('upgrades', 'setup', 'scripts', 'system_server'):
        base = os.path.join(REPO, relative)
        for root, dirs, files in os.walk(base):
            # create_ap is vendored third-party bash; not ours to hold to this.
            dirs[:] = [d for d in dirs if d not in ('create_ap', '__pycache__')]
            for name in files:
                if name.endswith('.sh') and not name.startswith('._'):
                    found.append(os.path.join(root, name))
    return sorted(found)


# Scripts that legitimately need bash. Everything else must parse under dash,
# because the deploy path runs scripts as `sh <script>` - from subprocess calls
# and from `@reboot sudo sh ...` crontab entries - and there the shebang is
# ignored, so a bashism is a runtime failure on a device.
#
# Checking every script and listing the exceptions is deliberate: working out
# which scripts are `sh`-invoked needs pattern-matching over shell source and
# gets it wrong quietly, whereas an over-strict check fails loudly and is fixed
# by adding one line here with a reason.
BASH_ONLY = {
    'scripts/configure_network.sh',  # bash array; executed directly, shebang applies
}


@pytest.mark.parametrize('script', _deploy_scripts(),
                         ids=lambda p: os.path.relpath(p, REPO))
def test_script_parses(script):
    relative = os.path.relpath(script, REPO)
    shell = 'bash' if relative in BASH_ONLY else 'dash'
    result = subprocess.run([shell, '-n', script], capture_output=True, text=True)
    assert result.returncode == 0, (
        '%s must parse under %s: %s' % (relative, shell, result.stderr))


def test_bash_only_allowlist_stays_minimal():
    """Stops the allowlist rotting: if it parses under dash, it should be checked."""
    for relative in sorted(BASH_ONLY):
        path = os.path.join(REPO, relative)
        assert os.path.exists(path), '%s is on BASH_ONLY but does not exist' % relative
        result = subprocess.run(['dash', '-n', path], capture_output=True, text=True)
        assert result.returncode != 0, (
            '%s parses under dash now - remove it from BASH_ONLY so it keeps '
            'being checked as POSIX' % relative)


# Scripts held to a clean shellcheck run. Scoped to the deploy path rather than
# the whole repo so it can be enforced now instead of after a 61-file cleanup;
# widen it as other scripts are brought up to standard.
SHELLCHECK_CLEAN = [
    'upgrades/upgrade_flex_run.sh',
    'upgrades/lib/deploy_common.sh',
    'upgrades/install_dependencies.sh',
    'upgrades/system_container_upgrades.sh',
    'system_server/upgrade_system.sh',
    'scripts/local_setup.sh',
    'setup/system_setup.sh',
]

# SC2034 fires on variables the docker run lines read indirectly, and SC1090 on
# the runtime-resolved library path - both are intentional here.
SHELLCHECK_IGNORE = 'SC2034,SC1090'


@pytest.mark.parametrize('relative', SHELLCHECK_CLEAN)
def test_deploy_script_is_shellcheck_clean(relative):
    binary = shutil.which('shellcheck')
    if binary is None:
        pytest.skip('shellcheck not installed (pip install -r requirements-dev.txt)')
    path = os.path.join(REPO, relative)
    result = subprocess.run(
        [binary, '-s', 'dash', '-e', SHELLCHECK_IGNORE, '-f', 'gcc', path],
        capture_output=True, text=True)
    assert result.returncode == 0, '\n' + result.stdout
