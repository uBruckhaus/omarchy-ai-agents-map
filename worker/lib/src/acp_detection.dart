import 'dart:io' show Platform;

import 'package:path/path.dart' as p;

import 'adapters.dart';
import 'desktop.dart' show whichIn;
import 'scan_files.dart';

String? _envValue(Map<String, String> env, String key) {
  final direct = env[key];
  if (direct != null) return direct;
  if (!Platform.isWindows) return null;
  final want = key.toLowerCase();
  for (final entry in env.entries) {
    if (entry.key.toLowerCase() == want) return entry.value;
  }
  return null;
}

/// Read-only Agent Client Protocol (ACP) readiness for an agent adapter.
///
/// Never executes external binaries during map scans; checks only the
/// adapter's declared `[acp]` metadata, installation state, and optional
/// companion adapter binary presence on `PATH`.
Map<String, dynamic> detectAgentAcp(
  Adapter adapter, {
  required bool installed,
  required Map<String, String> environment,
}) {
  final acp = adapter.table('acp');
  if (acp.isEmpty) {
    return const {'supported': false, 'ready': false};
  }
  final argv = [
    for (final word in acp['argv'] as List? ?? const [])
      if (word is String) word,
  ];
  final companion = acp['companion'] as String?;
  final caps = <String, bool>{
    for (final entry in (acp['capabilities'] as Map? ?? const {}).entries)
      if (entry.key is String && entry.value is bool)
        entry.key as String: entry.value as bool,
  };
  final pathEnv = _envValue(environment, 'PATH') ?? '';
  final companionFound = companion == null || companion.isEmpty
      ? installed
      : (whichIn(companion, pathEnv) != null);
  final ready = installed && argv.isNotEmpty && companionFound;
  final projectEnforced = acp['project_enforced'] == true;
  return {
    'supported': true,
    'ready': ready,
    'project_enforced': projectEnforced,
    'argv': argv,
    if (companion != null && companion.isNotEmpty) 'companion': companion,
    'protocol_version': acp['protocol_version'] as int? ?? 1,
    'capabilities': caps,
  };
}

/// Read-only filesystem inspection for ACP host clients (editors/IDEs).
///
/// Uses only [ScanFiles] bounded reads without executing external binaries or
/// touching credentials.
List<Map<String, dynamic>> detectAcpClients(
  ScanFiles files, {
  Map<String, String>? environment,
}) {
  final clients = <Map<String, dynamic>>[];
  final env = environment ?? Platform.environment;
  final appData = _envValue(env, 'APPDATA');
  final localAppData = _envValue(env, 'LOCALAPPDATA');

  final zedCandidates = [
    '~/.config/zed/settings.json',
    if (Platform.isWindows) '~/AppData/Roaming/Zed/settings.json',
    if (appData != null && appData.isNotEmpty)
      p.join(appData, 'Zed', 'settings.json'),
  ];
  Map<String, dynamic> zedJson = const {};
  var zedExists =
      files.exists('~/.config/zed') ||
      (Platform.isWindows && files.exists('~/AppData/Roaming/Zed')) ||
      (appData != null &&
          appData.isNotEmpty &&
          files.exists(p.join(appData, 'Zed')));
  for (final cand in zedCandidates) {
    final parsed = files.json(cand);
    if (parsed.isNotEmpty) {
      zedJson = parsed;
      zedExists = true;
      break;
    }
  }
  final hasZedConfig =
      zedJson.containsKey('agent_servers') || zedJson.containsKey('agent');
  if (hasZedConfig || zedExists) {
    clients.add({'id': 'zed', 'name': 'Zed', 'configured': hasZedConfig});
  }

  final nvimLazyDirs = [
    '~/.local/share/nvim/lazy',
    if (Platform.isWindows) '~/AppData/Local/nvim-data/lazy',
    if (localAppData != null && localAppData.isNotEmpty)
      p.join(localAppData, 'nvim-data', 'lazy'),
  ];
  final nvimLazy = [
    for (final dir in nvimLazyDirs) ...files.list(dir, limit: 200),
  ];
  final nvimAcp = nvimLazy.any((entry) {
    final name = p.basename(entry).toLowerCase();
    return name.contains('avante') ||
        name.contains('codecompanion') ||
        name.contains('acp');
  });
  final nvimExists =
      nvimAcp ||
      files.exists('~/.config/nvim') ||
      (Platform.isWindows && files.exists('~/AppData/Local/nvim')) ||
      (localAppData != null &&
          localAppData.isNotEmpty &&
          files.exists(p.join(localAppData, 'nvim')));
  if (nvimExists) {
    clients.add({'id': 'neovim', 'name': 'Neovim', 'configured': nvimAcp});
  }

  final jetbrainsDirs = [
    ...files.list('~/.config/JetBrains', limit: 64),
    if (Platform.isWindows)
      ...files.list('~/AppData/Roaming/JetBrains', limit: 64),
    if (Platform.isWindows)
      ...files.list('~/AppData/Local/JetBrains', limit: 64),
    if (appData != null && appData.isNotEmpty)
      ...files.list(p.join(appData, 'JetBrains'), limit: 64),
    if (localAppData != null && localAppData.isNotEmpty)
      ...files.list(p.join(localAppData, 'JetBrains'), limit: 64),
  ];
  if (jetbrainsDirs.isNotEmpty) {
    clients.add({
      'id': 'jetbrains',
      'name': 'JetBrains IDEs',
      'configured': false,
    });
  }

  for (final (id, name, dir, winSettings) in [
    (
      'vscode',
      'VS Code',
      '~/.vscode/extensions',
      appData != null && appData.isNotEmpty
          ? p.join(appData, 'Code', 'User', 'settings.json')
          : null,
    ),
    (
      'cursor',
      'Cursor',
      '~/.cursor/extensions',
      appData != null && appData.isNotEmpty
          ? p.join(appData, 'Cursor', 'User', 'settings.json')
          : null,
    ),
  ]) {
    final exts = files.list(dir, limit: 300);
    final winFound =
        winSettings != null && files.exists(p.dirname(winSettings));
    if (exts.isNotEmpty || winFound) {
      final configured = exts.any(
        (entry) => p.basename(entry).toLowerCase().contains('acp'),
      );
      clients.add({'id': id, 'name': name, 'configured': configured});
    }
  }

  return clients;
}
