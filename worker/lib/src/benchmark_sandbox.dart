import 'dart:convert';
import 'dart:io';

import 'package:path/path.dart' as p;

import 'benchmark_cli.dart';

/// Run a catalog-resolved CLI in a disposable filesystem and network namespace.
/// The caller owns the child, its time limit and the HTTP policy on [socket].
/// In session mode stdin carries only the controlled session commands.
Future<Process> launchBenchmarkAgent({
  required String agent,
  required String program,
  required String home,
  required String socket,
  required String model,
  required int context,
  required String prompt,
  required String marker,
  bool session = false,
}) async {
  if (!Platform.isLinux ||
      !(const {'pi', 'omp', 'hermes', 'openclaw'}.contains(agent) ||
          !session && const {'opencode', 'dsh'}.contains(agent)) ||
      !p.isAbsolute(program) ||
      p.basename(program) != agent ||
      !p.isAbsolute(home) ||
      home != p.normalize(home) ||
      home == '/' ||
      !p.isAbsolute(socket) ||
      FileSystemEntity.typeSync(socket, followLinks: false) !=
          FileSystemEntityType.unixDomainSock ||
      model.isEmpty ||
      model.length > 512 ||
      context <= 0 ||
      (session ? marker.isNotEmpty || prompt.isNotEmpty : prompt.isEmpty)) {
    throw const FormatException('Invalid agent benchmark');
  }
  final binary = File(program).resolveSymbolicLinksSync();
  if (!File(binary).existsSync() || File(binary).statSync().mode & 0x49 == 0) {
    throw const FormatException('Agent executable unavailable');
  }

  final profile = agent == 'hermes' ? home : '/home/bench';
  final mounts = <String>[];
  if (agent == 'hermes') {
    _hermesRuntime(home, mounts, session);
  } else if (agent == 'openclaw') {
    _runtime(home, '.openclaw/tools', mounts);
  }
  const url = 'http://127.0.0.1:8080/v1';
  const provider = 'benchmark-local';
  final spec = {
    'baseUrl': url,
    'api': 'openai-completions',
    'apiKey': 'local',
    'models': [
      {'id': model, 'name': model, 'contextWindow': context},
    ],
  };
  final read = marker.isNotEmpty;
  final files = <String, Object>{};
  final args = <String>[];
  switch (agent) {
    case 'opencode':
    case 'dsh':
      configureBenchmarkCli(
        agent: agent,
        binary: binary,
        home: home,
        model: model,
        context: context,
        prompt: prompt,
        read: read,
        url: url,
        provider: provider,
        args: args,
        files: files,
        mounts: mounts,
      );
    case 'omp':
      // Oh My Pi reads YAML (including JSON) and uses a model role.
      files['.omp/agent/models.yml'] = {
        'providers': {provider: spec},
      };
      files['.omp/agent/config.yml'] = {
        'modelRoles': {'default': '$provider/$model'},
      };
      args.addAll([
        if (session) ...['--mode', 'rpc'] else '--print',
        '--no-session',
        '--no-title',
        '--offline',
        '--untrusted-project',
        '--no-context-files',
        '--no-rules',
        '--thinking',
        'off',
        // --no-tools disables discovery and permits only explicit built-ins.
        '--no-tools',
        if (read) ...['--tools', 'read'],
        if (!session) prompt,
      ]);
    case 'pi':
      files['.pi/agent/models.json'] = {
        'providers': {provider: spec},
      };
      files['.pi/agent/settings.json'] = {
        'defaultProvider': provider,
        'defaultModel': model,
      };
      args.addAll([
        if (session) ...['--mode', 'rpc', '--no-mcp'] else '--print',
        '--no-session',
        '--no-extensions',
        '--no-skills',
        '--thinking',
        'off',
        if (read) ...['--tools', 'read'] else '--no-tools',
        if (!session) prompt,
      ]);
    case 'hermes':
      // JSON is a YAML subset. Never interpolate a model into a YAML key.
      files['.hermes/config.yaml'] = {
        if (session) ...{
          'platform_toolsets': {'acp': <String>[]},
          // An automatic title would add a second, unrelated model call.
          'auxiliary': {
            'title_generation': {
              'enabled': false,
              'model_upgrade_enabled': false,
            },
          },
        },
        'model': {
          'default': model,
          'provider': provider,
          'context_length': context,
        },
        'providers': {
          provider: {
            'name': 'Benchmark',
            'api': url,
            'api_key': 'local',
            'default_model': model,
            'discover_models': false,
            'models': {
              model: {'context_length': context},
            },
          },
        },
      };
      if (session) {
        args.add('acp');
        break;
      }
      args.addAll([
        'chat',
        '--query',
        prompt,
        '--oneshot',
        '--quiet',
        '--ignore-rules',
        '--max-turns',
        '3',
        '-t',
        read ? 'file' : 'todo',
      ]);
    case 'openclaw':
      files['.openclaw/openclaw.json'] = {
        'tools': read
            ? {
                'allow': ['read'],
              }
            : {
                'deny': ['*'],
              },
        'agents': {
          'defaults': {
            'model': {'primary': '$provider/$model'},
          },
        },
        'models': {
          'mode': 'merge',
          'providers': {provider: spec},
        },
      };
      if (session) {
        args.addAll(['acp', '--no-prefix-cwd', '--provenance', 'off']);
        break;
      }
      args.addAll([
        'agent',
        'exec',
        '--cwd',
        '/project',
        '--thinking',
        'off',
        '--json',
        '--local-model-lean',
        '--timeout',
        '45',
        prompt,
      ]);
  }
  final child = await Process.start(
    '/usr/bin/bwrap',
    [
      '--unshare-all',
      '--unshare-user',
      '--disable-userns',
      '--new-session',
      '--die-with-parent',
      '--clearenv',
      '--cap-drop',
      'ALL',
      '--hostname',
      'benchmark',
      '--ro-bind',
      '/usr',
      '/usr',
      '--symlink',
      'usr/bin',
      '/bin',
      '--symlink',
      'usr/bin',
      '/sbin',
      '--symlink',
      'usr/lib',
      '/lib',
      '--symlink',
      'usr/lib64',
      '/lib64',
      '--proc',
      '/proc',
      '--dev',
      '/dev',
      '--dir',
      '/etc',
      '--tmpfs',
      '/tmp',
      '--tmpfs',
      '/project',
      '--tmpfs',
      profile,
      if (!session) ...['--ro-bind-data', '0', '/project/proof.txt'],
      '--ro-bind',
      binary,
      '/cli/$agent',
      '--ro-bind',
      socket,
      '/run/provider.sock',
      ...mounts,
      '--chdir',
      '/project',
      '--setenv',
      'PATH',
      '/usr/bin:/bin',
      '--setenv',
      'HOME',
      profile,
      '--setenv',
      'USER',
      'bench',
      '--setenv',
      'LANG',
      'C.UTF-8',
      '--setenv',
      'TERM',
      'dumb',
      '--setenv',
      'PI_SKIP_VERSION_CHECK',
      '1',
      '--setenv',
      'HERMES_HOME',
      '$profile/.hermes',
      '--',
      '/bin/sh',
      '-eu',
      '-c',
      _start,
      'benchmark',
      for (final entry in files.entries) ...[
        entry.key,
        jsonEncode(entry.value),
      ],
      '--',
      agent == 'dsh'
          ? '/cli/node_modules/@deepseek-ai/dsh/lib/bin.js'
          : '/cli/$agent',
      ...args,
    ],
    includeParentEnvironment: false,
    environment: const {'PATH': '/usr/bin:/bin'},
  );
  if (session) return child;
  // Send proof only to the read-only file. Keeping it off argv and out of
  // the environment also hides it from process listings and tool metadata.
  try {
    child.stdin.add(utf8.encode(marker));
    await child.stdin.close();
    return child;
  } on Object {
    child.kill(ProcessSignal.sigkill);
    rethrow;
  }
}

// Only positional arguments carry data. No model, prompt, path or marker is
// evaluated as shell code. All writes below are in bubblewrap's private root.
const _start = r'''
umask 077
printf 'bench:x:%s:%s::%s:/bin/sh\n' "$(id -u)" "$(id -g)" "$HOME" > /etc/passwd
printf 'bench:x:%s:\n' "$(id -g)" > /etc/group
printf '127.0.0.1 localhost\n' > /etc/hosts
while [ "$1" != -- ]; do
  mkdir -p "$HOME/$(dirname "$1")"
  printf '%s\n' "$2" > "$HOME/$1"
  shift 2
done
shift
/usr/bin/socat TCP4-LISTEN:8080,bind=127.0.0.1,reuseaddr,fork UNIX-CONNECT:/run/provider.sock &
relay=$!
# Wait for the loopback listener without sending a probe to the provider.
until grep -q '0100007F:1F90 .* 0A ' /proc/net/tcp; do
  kill -0 "$relay"
  sleep 0.01
done
# ACP needs a gateway. Keep it inside this temporary network and PID namespace.
if [ "$1" = /cli/openclaw ] && [ "$2" = acp ]; then
  export OPENCLAW_GATEWAY_TOKEN="$(cat /proc/sys/kernel/random/uuid)"
  /cli/openclaw gateway run --port 18789 --bind loopback --allow-unconfigured --auth token </dev/null >&2 &
  gateway=$!
  retries=300
  until grep -q '0100007F:4965 .* 0A ' /proc/net/tcp; do
    # A terminated process can still have a PID until it is reaped.
    grep -q '^State:[[:space:]]*[^[:space:]ZX]' "/proc/$gateway/status" || exit 1
    retries=$((retries - 1))
    [ "$retries" -gt 0 ] || exit 1
    sleep 0.1
  done
fi
exec "$@"
''';

// The installed launchers use absolute paths to packaged runtimes. Expose
// those paths alone, never their profile, enclosing home or user bin folder.
void _runtime(String home, String relative, List<String> mounts) {
  final path = p.join(home, relative);
  final dir = Directory(path);
  if (!dir.existsSync()) return;
  final real = dir.resolveSymbolicLinksSync();
  if (p.basename(real) != p.basename(path)) {
    throw const FormatException('Invalid runtime directory');
  }
  mounts.addAll(['--ro-bind', real, path]);
}

void _hermesRuntime(String home, List<String> mounts, bool session) {
  _runtime(home, '.hermes/tools', mounts);
  final installs = Directory(p.join(home, '.hermes/installs'));
  if (installs.existsSync()) {
    for (final item
        in installs.listSync(followLinks: false).whereType<Directory>()) {
      if (!RegExp(r'^[0-9a-f]{16}$').hasMatch(p.basename(item.path))) continue;
      for (final sub in ['bootstrap', 'inputs', 'pm-runtime']) {
        _runtime(item.path, sub, mounts);
      }
      final envs = Directory(p.join(item.path, 'environments'));
      if (envs.existsSync()) {
        for (final e
            in envs.listSync(followLinks: false).whereType<Directory>()) {
          if (!RegExp(r'^[0-9a-f]{32}$').hasMatch(p.basename(e.path))) continue;
          for (final sub in ['venv', 'workspace']) {
            _runtime(e.path, sub, mounts);
          }
        }
      }
      final facts = p.join(item.path, 'facts.json');
      if (FileSystemEntity.typeSync(facts, followLinks: false) ==
          FileSystemEntityType.file) {
        mounts.addAll(['--ro-bind', facts, facts]);
      }
    }
  }
  const root = '.hermes/hermes-agent';
  final dir = Directory(p.join(home, root));
  if (!dir.existsSync()) return;
  _runtime(home, '$root/.hermes/bin', mounts);
  // Exclude the checkout's dotfiles, repository metadata and local settings.
  for (final entry in dir.listSync(followLinks: false)) {
    final name = p.basename(entry.path);
    if ((entry is File && name.endsWith('.py')) ||
        (entry is Directory &&
            {
              if (session) 'acp_adapter',
              'agent',
              'approval',
              'assets',
              'cron',
              'gateway',
              'hermes',
              'hermes_agent',
              'hermes_cli',
              'hermes_platform',
              'hermes_sdk',
              'hermes_secret_port',
              'locales',
              'persistence',
              'plugins',
              'pm',
              'providers',
              'session_rules',
              'skills',
              'terminal_backends',
              'tools',
            }.contains(name))) {
      mounts.addAll(['--ro-bind', entry.path, entry.path]);
    }
  }
}
