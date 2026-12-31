import 'dart:io';
import 'package:path/path.dart' as p;

import 'agent_catalog.dart';
import 'ollama_probe.dart';
import 'provider_facts.dart';
import 'provider_scans.dart';
import 'provider_watch.dart' show WatchSystem;
import 'pty_sessions.dart';

const _host = '127.0.0.1:11434';
const _base = 'http://$_host';
final _loopback = RegExp(r'^(?:http://)?(?:localhost|127\.0\.0\.1):11434/?$');

bool ollamaSessionAgent(AgentRecord agent) =>
    Platform.isLinux &&
    agent.installed &&
    agent.adapter.facts['chat_app'] != true &&
    const {'codex', 'claude'}.contains(agent.command) &&
    agent.adapter.table('details')['reader'] == agent.command;

bool validLocalModel(String model) =>
    model.length <= 160 &&
    ollamaProbeName(model) &&
    !model.toLowerCase().contains('cloud');

/// Verify that the server itself holds the selected IPv4 loopback listener.
/// A same-user process with a similar name, or a stale unit, is insufficient.
bool _ownsListener(ProviderScans scans, int pid) {
  final files = scans.files;
  final text = files.text('${scans.proc}/net/tcp', allowRootOwned: true);
  if (text == null) return false;
  final sockets = WatchSystem(files, scans).socketInodes({pid});
  var found = false;
  for (final line in text.split('\n').skip(1)) {
    final fields = line.trim().split(RegExp(r'\s+'));
    // procfs represents 127.0.0.1:11434 in hexadecimal.
    if (fields.length < 10 ||
        fields[3] != '0A' ||
        fields[1] != '0100007F:2CAA') {
      continue;
    }
    if (int.tryParse(fields[7]) != files.posix.uid ||
        !sockets.contains(fields[9])) {
      return false;
    }
    found = true;
  }
  return found;
}

/// Inspect one local server's actual store. Never fall back to another
/// store if its configuration, process or selected model has gone away.
({bool running, List<String> models}) localOllamaModels(
  ProviderScans scans, {
  String? selected,
}) {
  const stopped = (running: false, models: <String>[]);
  if (!(visibleProviderFacts['local'] as List).any(
    (f) => f['key'] == 'ollama',
  )) {
    return stopped;
  }
  final servers = scans.processes().where(
    (p) => p.comm == 'ollama' && p.argv.skip(1).take(2).contains('serve'),
  );
  final server = servers.singleOrNull;
  if (server == null || !_ownsListener(scans, server.pid)) return stopped;
  final files = scans.files;
  final inherited = files.identity.environment['OLLAMA_HOST'];
  final config = scans.unit('ollama').$2;
  final env = scans.processEnv(server.pid, {
    'HOME',
    'OLLAMA_MODELS',
    'OLLAMA_HOST',
  });
  for (final host in [inherited, env['OLLAMA_HOST'] ?? config['OLLAMA_HOST']]) {
    if (host != null && !_loopback.hasMatch(host)) return stopped;
  }
  final home = env['HOME'] ?? files.identity.home;
  final folder =
      env['OLLAMA_MODELS'] ??
      config['OLLAMA_MODELS'] ??
      p.join(home, '.ollama', 'models');
  if (!p.isAbsolute(folder) || folder.contains('\x00')) return stopped;
  final models = [
    for (final name in scans.ollamaModels(folder))
      if ((selected == null || name == selected) &&
          validLocalModel(name) &&
          OllamaProbe.localSessionModel(files, folder, name))
        name,
  ]..sort();
  return (running: true, models: models);
}

/// No inherited account, proxy, plugin, profile or provider overrides.
/// The user's project stays the working directory. All CLI state is private.
String startOllamaSession(
  PtySessions sessions,
  String command,
  String program,
  String model,
  String folder,
  Map<String, String> source,
) {
  final home = Directory.systemTemp.createTempSync('maprisma-local-agent-');
  void cleanup() {
    try {
      home.deleteSync(recursive: true);
    } on FileSystemException {
      // The session may have already removed its temporary home.
    }
  }

  try {
    final env = {
      for (final key in const [
        'PATH',
        'TERM',
        'COLORTERM',
        'LANG',
        'LC_ALL',
        'LC_CTYPE',
        'USER',
        'LOGNAME',
        'TZ',
        'SHELL',
      ])
        if (source.containsKey(key)) key: source[key]!,
      'HOME': home.path,
      'TMPDIR': (Directory('${home.path}/tmp')..createSync()).path,
      'NO_PROXY': '127.0.0.1,localhost',
      'OLLAMA_HOST': _host,
    };
    final argv = [program];
    switch (command) {
      case 'codex':
        env['CODEX_HOME'] = (Directory(
          '${home.path}/.codex',
        )..createSync()).path;
        env['CODEX_OSS_BASE_URL'] = '$_base/v1';
        argv.addAll(['--oss', '--local-provider', 'ollama', '-m', model]);
      case 'claude':
        env.addAll({
          'CLAUDE_CONFIG_DIR': '${home.path}/.claude',
          'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1',
          'ANTHROPIC_BASE_URL': _base,
          'ANTHROPIC_AUTH_TOKEN': 'ollama',
          'ANTHROPIC_API_KEY': '',
        });
        argv.addAll([
          '--bare',
          '--setting-sources',
          'user',
          '--strict-mcp-config',
          '--model',
          model,
        ]);
      default:
        throw const FormatException('Unsupported local agent');
    }
    final ident = sessions.start(command, argv, folder, env);
    sessions.items[ident]!.onDispose = cleanup;
    return ident;
  } catch (_) {
    cleanup();
    rethrow;
  }
}
