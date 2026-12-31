import 'dart:io';
import 'package:path/path.dart' as p;
import 'core_assets.g.dart' show windowsPackages;

/// Package identities come only from the bundled Windows catalog.
String? windowsPackage(String kind, String key) =>
    (windowsPackages[kind] as Map?)?[key] as String?;

/// Include standard per-user install locations even before Explorer refreshes
/// the PATH inherited by the running app.
String windowsProgramPath(Map<String, String> environment) {
  final env = {
    for (final e in environment.entries) e.key.toUpperCase(): e.value,
  };
  final local = env['LOCALAPPDATA'], roaming = env['APPDATA'];
  return <String>{
    for (final dir in (env['PATH'] ?? '').split(';'))
      if (p.isAbsolute(dir.trim().replaceAll('"', '')))
        dir.trim().replaceAll('"', ''),
    if (local != null) ...[
      p.join(local, 'Microsoft', 'WindowsApps'),
      p.join(local, 'Microsoft', 'WinGet', 'Links'),
      p.join(local, 'Programs', 'Ollama'),
      p.join(local, 'Programs', 'Jan'),
      p.join(local, 'Programs', 'LM Studio'),
      p.join(local, 'agy', 'bin'),
    ],
    if (roaming != null) p.join(roaming, 'npm'),
    if (env['PROGRAMFILES'] case final String programs)
      p.join(programs, 'nodejs'),
    if (env['USERPROFILE'] case final String home)
      p.join(home, '.local', 'bin'),
  }.join(';');
}

bool windowsInstallAvailable(
  String kind,
  String key, [
  Map<String, String>? env,
]) => windowsInstall(kind, key, env ?? Platform.environment) != null;

List<String>? windowsInstall(String kind, String key, Map<String, String> env) {
  final path = windowsProgramPath(env);
  String? program(String name) {
    for (final dir in path.split(';')) {
      if (!p.isAbsolute(dir)) continue;
      final file = p.join(dir, name);
      if (File(file).existsSync()) return file;
    }
    return null;
  }

  final id = windowsPackage(kind, key);
  if (id != null) {
    // App execution aliases are reparse points. Following one to stat it
    // fails even though CreateProcess can start it.
    final local = env['LOCALAPPDATA'];
    final alias = local == null
        ? null
        : p.join(local, 'Microsoft', 'WindowsApps', 'winget.exe');
    final exe =
        alias != null &&
            p.isAbsolute(alias) &&
            FileSystemEntity.isLinkSync(alias)
        ? alias
        : program('winget.exe');
    if (exe == null) return null;
    return [
      exe,
      'install',
      '--id',
      id,
      '--exact',
      '--source',
      'winget',
      '--no-upgrade',
      if (kind == 'runtime') '--disable-interactivity',
    ];
  }
  if (kind != 'agent') return null;
  final package = windowsPackage('npm', key);
  if (package == null) return null;
  final npm = program('npm.cmd');
  if (npm == null) return null;
  return [npm, 'install', '--global', package];
}

String windowsInstallText(List<String> argv) =>
    [p.windows.basename(argv.first), ...argv.skip(1)].join(' ');
