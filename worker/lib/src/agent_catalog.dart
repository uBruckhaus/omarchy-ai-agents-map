import 'dart:convert';
import 'dart:io';
import 'windows_install.dart';
import 'package:maprisma_core_kit/ai.dart' show effectiveHelperEnvironment;
import 'package:path/path.dart' as p;
import 'adapters.dart';
import 'desktop_clients.dart';
import 'desktop.dart';
import 'desktop_schedules.dart' show ProjectScheduler;
import 'identity.dart';
import 'scan_files.dart';

/// Enriches [env] with `PATH` directories from systemd user `environment.d`
/// files on Linux so desktop/AppImage sessions discover CLI agents installed in
/// custom directories (e.g. `/mnt/Data/Ai/bin`).
Map<String, String> helperEnvironment(Map<String, String> env, String home) =>
    Platform.isLinux
    ? effectiveHelperEnvironment(env, home: home)
    : Platform.isWindows
    ? {
        for (final e in env.entries)
          if (e.key.toUpperCase() != 'PATH') e.key: e.value,
        'PATH': windowsProgramPath(env),
      }
    : Map<String, String>.from(env);

/// Returns the `PATH` value from [env], handling Windows' case-insensitive
/// `Path` key.
String pathEnvValue(Map<String, String> env) {
  final direct = env['PATH'];
  if (direct != null) return direct;
  if (Platform.isWindows) {
    for (final entry in env.entries) {
      if (entry.key.toLowerCase() == 'path') return entry.value;
    }
  }
  return '';
}

/// Returns a copy of [env] with [binary]'s directory prepended to `PATH` when
/// [binary] is absolute and that directory is not already listed.
Map<String, String> withBinaryDirOnPath(
  Map<String, String> env,
  String binary,
) {
  final out = Map<String, String>.from(env);
  if (!p.isAbsolute(binary)) return out;
  final dir = p.normalize(p.dirname(binary));
  final sep = Platform.isWindows ? ';' : ':';
  var key = 'PATH';
  if (!out.containsKey(key) && Platform.isWindows) {
    for (final k in out.keys) {
      if (k.toLowerCase() == 'path') {
        key = k;
        break;
      }
    }
  }
  final current = out[key] ?? '';
  final segments = [
    for (final s in current.split(sep))
      if (s.isNotEmpty) s,
  ];
  final present = segments.any(
    (s) => Platform.isWindows
        ? p.windows.equals(p.windows.normalize(s), p.windows.normalize(dir))
        : p.equals(p.normalize(s), dir),
  );
  if (!present) {
    out[key] = segments.isEmpty ? dir : '$dir$sep$current';
  }
  return out;
}

final class _UnusedDesktop implements Desktop {
  const _UnusedDesktop();
  @override
  String get name => '';
  @override
  String? get themeDir => null;
  @override
  Map<String, String> themeColors() => const {};
  @override
  Map<String, String> fonts() => const {};
  @override
  bool openTerminal(List<String> argv, String cwd) => false;
  @override
  bool runStepsInTerminal(List<List<String>> steps, String prompt) => false;
  @override
  ProjectScheduler get projectScheduler =>
      throw UnimplementedError('Unused desktop adapter');
}

/// Resolves the real executable for [adapter] using [env] (including Linux
/// `environment.d/*.conf` `PATH` entries) and [home].
String? resolveAgentBinary(
  Adapter adapter,
  Map<String, String> env,
  String home,
) {
  final normalized = {...env, if (home.isNotEmpty) 'HOME': home};
  final files = ScanFiles(AppIdentity(environment: normalized));
  return AgentCatalog(
    files,
    const _UnusedDesktop(),
    adapters: [adapter],
  ).resolveProgram(adapter);
}

final class AgentRecord {
  AgentRecord(
    this.adapter, {
    required this.name,
    required this.icon,
    this.iconFont = '',
    required this.installed,
    this.version = '',
    this.source = '',
    this.isDefault = false,
  });
  final Adapter adapter;
  final String name, icon, iconFont;
  final bool installed, isDefault;
  final String version, source;
  String get command => adapter.command;
  String? get desktopClient => DesktopClients.clientId(adapter.facts);
  Map<String, dynamic> toJson() => {
    'command': command,
    'name': name,
    'icon': icon,
    'icon_font': iconFont,
    'installed': installed,
    'version': version,
    'source': source,
    'default': isDefault,
    'desktop_client': ?desktopClient,
  };
}

const robotIcon = '\u{f06a9}';
const agentMenu = '/usr/share/omarchy/default/omarchy/omarchy-menu.jsonc';
final _menuEntry = RegExp(
  r'^\s*"setup\.default\.agent\.([a-z0-9-]{1,64})"\s*:\s*(\{.*\})\s*,?\s*$',
  multiLine: true,
);
final _agentName = RegExp(r'^[a-z0-9][a-z0-9-]{0,63}$');

/// Python's str[:n]: code points, not UTF-16 units.
String _points(String text, int n) => String.fromCharCodes(text.runes.take(n));

final class AgentCatalog {
  AgentCatalog(this.files, this.desktop, {List<Adapter>? adapters})
    : adapters = adapters ?? builtinAdapters();
  final ScanFiles files;
  final Desktop desktop;
  List<Adapter> adapters;
  Adapter? adapter(String command) {
    for (final a in [
      ...adapters.where((a) => (a.facts['offered'] ?? true) == true),
      ...adapters.where((a) => a.facts['offered'] == false),
    ]) {
      if (a.command == command) return a;
    }
    return null;
  }

  List<String> installCandidates(String spec) {
    final base = spec.split('[').first;
    return {
          base
              .replaceAll(RegExp(r'[:/@]+'), '-')
              .replaceAll(RegExp(r'^-+|-+$'), ''),
          base.split('/').last.split(':').last.replaceFirst(RegExp(r'^@+'), ''),
        }
        .where(
          (s) =>
              RegExp(r'^[A-Za-z0-9][A-Za-z0-9._+\-]{0,127}$').hasMatch(s) &&
              !s.contains('..'),
        )
        .toList();
  }

  String? wrapperSpec(String command) {
    final text = files.text('~/.local/bin/$command', limit: 4096);
    final found = RegExp(
      r'^exec mise x "([^"\n]{1,512})" -- "([A-Za-z0-9._-]{1,64})" "\$@"$',
      multiLine: true,
    ).firstMatch(text ?? '');
    return found != null && found[2] == command ? found[1] : null;
  }

  bool ownInstall(String command) {
    final path = files.expand('~/.local/bin/$command');
    if (FileSystemEntity.typeSync(path, followLinks: false) ==
        FileSystemEntityType.link) {
      try {
        final target = File(path).resolveSymbolicLinksSync();
        return FileSystemEntity.typeSync(target) == FileSystemEntityType.file;
      } on FileSystemException {
        return false;
      }
    }
    final fdPath = FileSystemEntity.typeSync(path, followLinks: false);
    if (fdPath != FileSystemEntityType.file) return false;
    final text = files.text(path, limit: 4096);
    return text == null ||
        !RegExp(r'^mise use -g', multiLine: true).hasMatch(text) &&
            wrapperSpec(command) == null;
  }

  /// Python link_version(): the version an own install's link names
  /// (~/.local/bin/claude -> ~/.local/share/claude/versions/2.1.322, Claude
  /// Code's own installer); '' otherwise.
  String linkVersion(String command) {
    final path = files.expand('~/.local/bin/$command');
    if (FileSystemEntity.typeSync(path, followLinks: false) !=
        FileSystemEntityType.link) {
      return '';
    }
    try {
      final name = p.basename(Link(path).targetSync());
      return RegExp(r'^[0-9][0-9A-Za-z.+_\-]{0,63}$').hasMatch(name)
          ? name
          : '';
    } on FileSystemException {
      return '';
    }
  }

  // Read only global mise configuration. Project settings and inactive tools
  // must never cause a new executable to be selected by a map scan.
  Map _miseConfig() {
    final env = files.identity.environment;
    final override = env['MISE_CONFIG_DIR'] ?? '';
    final xdg = env['XDG_CONFIG_HOME'] ?? '';
    final dir = p.isAbsolute(override)
        ? override
        : p.join(p.isAbsolute(xdg) ? xdg : files.expand('~/.config'), 'mise');
    return files.toml(p.join(dir, 'config.toml'));
  }

  String get miseLocal => p.join(_miseData, 'installs');

  String? miseRequest(String spec) {
    final tools = _miseConfig()['tools'];
    final request = tools is Map ? tools[spec] : null;
    return request is String ? request : null;
  }

  Iterable<String> miseRoots(String spec) sync* {
    yield miseLocal;
    if (!Platform.isLinux) return;
    final config = _miseConfig();
    final settings = config['settings'], tools = config['tools'];
    if (settings is! Map || tools is! Map || !tools.containsKey(spec)) return;
    final roots = settings['shared_install_dirs'];
    if (roots is! List) return;
    for (final root in roots.take(32)) {
      if (root is String &&
          p.isAbsolute(root) &&
          root.length < 4096 &&
          !root.contains(':') &&
          !root.contains('\x00') &&
          !p.split(root).contains('..')) {
        yield p.normalize(root);
      }
    }
  }

  Iterable<String> _miseBins(
    String folder,
    String version,
    String command,
  ) sync* {
    final dir = p.join(folder, version);
    if (!Platform.isWindows && dir.contains(':')) return;
    yield p.join(dir, '.mise-bins');
    yield p.join(dir, 'bin');
    yield dir;
    yield p.join(dir, command);
    yield p.join(dir, 'node_modules', '.bin');
    // Some release archives retain a command_version_platform directory.
    // Require one unambiguous directory, without following a directory link.
    final nested = files
        .list(dir, limit: 65)
        .where(
          (entry) =>
              p.basename(entry).startsWith('${command}_${version}_') &&
              !p.basename(entry).contains(':') &&
              FileSystemEntity.typeSync(entry, followLinks: false) ==
                  FileSystemEntityType.directory,
        );
    if (nested.length == 1) yield nested.single;
  }

  String? miseInstall(
    String spec, {
    String? command,
    bool includeDamaged = false,
  }) {
    final names = installCandidates(spec);
    final local = miseLocal;
    for (final root in miseRoots(spec)) {
      for (final name in names) {
        final path = p.join(root, name);
        if (FileSystemEntity.typeSync(path, followLinks: false) !=
            FileSystemEntityType.directory) {
          continue;
        }
        final versions = files
            .list(path)
            .where(
              (entry) =>
                  FileSystemEntity.typeSync(entry, followLinks: false) ==
                  FileSystemEntityType.directory,
            );
        if (versions.isEmpty) continue;
        if (root == local) return path;
        // A shared root may still have other systems' versions or a
        // partially downloaded tool. Require a real executable here.
        final version = miseVersion(path);
        if (command == null ||
            version.isEmpty ||
            !versions.contains(p.join(path, version))) {
          continue;
        }
        for (final bin in _miseBins(path, version, command)) {
          final program = whichIn(command, bin);
          if (program != null && !lazyLauncher(program)) return path;
        }
        // A selected shared install can lose its executable. Require mise's
        // local version link in addition to the global registration. A mere
        // partial download is neither a launchable agent nor a repair target.
        if (includeDamaged && miseRequest(spec) == 'latest') {
          try {
            final link = Link(p.join(path, 'latest'));
            if (link.resolveSymbolicLinksSync() == p.join(path, version)) {
              return path;
            }
          } on FileSystemException {
            // Unregistered, missing or broken link.
          }
        }
      }
    }
    return null;
  }

  String miseVersion(String folder) {
    final version = RegExp(r'^[0-9][0-9A-Za-z.+_\-]{0,63}$');
    for (final name in ['global', 'latest']) {
      try {
        final target = p.basename(Link(p.join(folder, name)).targetSync());
        if (version.hasMatch(target)) return target;
      } on FileSystemException {
        /* ordinary version folders below */
      }
    }
    final candidates = files
        .list(folder)
        .where(
          (path) =>
              FileSystemEntity.typeSync(path, followLinks: false) ==
                  FileSystemEntityType.directory &&
              version.hasMatch(p.basename(path)),
        )
        .toList();
    candidates.sort(
      (a, b) =>
          File(b).statSync().modified.compareTo(File(a).statSync().modified),
    );
    return candidates.isEmpty ? '' : p.basename(candidates.first);
  }

  String? packageVersion(String name, {String? requireCommand}) {
    final root = files.identity.environment['MAPRISMA_SCAN_SYSTEM_ROOT'] ?? '';
    for (final path in files.list(
      '$root/var/lib/pacman/local',
      limit: 40000,
      allowRootOwned: true,
    )) {
      final entry = p.basename(path);
      if (!entry.startsWith('$name-')) continue;
      final parts = entry.substring(name.length + 1).split('-');
      if (parts.length == 2 &&
          parts[0].isNotEmpty &&
          parts[1].replaceAll('.', '').isNotEmpty &&
          RegExp(r'^[0-9.]+$').hasMatch(parts[1])) {
        final version = parts[0].split(':').last;
        // Only a real folder of pacman's database, and a plain version.
        if (FileSystemEntity.typeSync(path, followLinks: false) ==
                FileSystemEntityType.directory &&
            RegExp(r'^[0-9][0-9A-Za-z.+_\-]{0,63}$').hasMatch(version)) {
          if (requireCommand != null) {
            // A package can ship only a bootstrap script or desktop app.
            // A namesake on PATH is not proof the package owns that CLI.
            final binary = systemProgram(requireCommand);
            if (binary == null ||
                !p.isAbsolute(binary) ||
                lazyLauncher(binary)) {
              continue;
            }
            final relative = p.relative(
              binary,
              from: root.isEmpty ? '/' : root,
            );
            final manifest = files.text(
              '$path/files',
              limit: 1024 * 1024,
              allowRootOwned: true,
            );
            if (manifest == null ||
                !const LineSplitter().convert(manifest).contains(relative)) {
              continue;
            }
          }
          return version;
        }
      }
    }
    return null;
  }

  bool _offered(Adapter a) => (a.facts['offered'] ?? true) == true;

  String _iconFont(Adapter a) =>
      a.facts['icon_font'] == 'omarchy' ? 'omarchy' : '';

  /// Python agents.FALLBACK: the offered adapters in their built-in order.
  List<(String, String, String, String)> get fallback => [
    for (final a in adapters.where(_offered))
      (a.command, a.label, a.icon, _iconFont(a)),
  ];

  /// Python desktop_*.agent_catalog(): Omarchy's agent menu, in its order (null:
  /// unreadable or the built-in list); generic desktops turn Omarchy glyphs into the robot.
  List<(String, String, String, String)>? desktopCatalog() {
    if (desktop.name != 'omarchy') {
      return [
        for (final (command, label, icon, font) in fallback)
          (
            command,
            label,
            font == 'omarchy' ? robotIcon : icon,
            font == 'omarchy' ? '' : font,
          ),
      ];
    }
    final found = <(String, String, String, String)>[];
    final text =
        files.text(agentMenu, limit: 1024 * 1024, allowRootOwned: true) ?? '';
    for (final match in _menuEntry.allMatches(text)) {
      Object? entry;
      try {
        entry = jsonDecode(match[2]!);
      } on FormatException {
        continue;
      }
      final command = match[1]!;
      if (entry is! Map || !_agentName.hasMatch(command)) continue;
      final label = entry['label'], icon = entry['icon'];
      if (label is! String || icon is! String) continue;
      found.add((
        command,
        _points(label, 40),
        _points(icon, 2),
        entry['iconFont'] == 'omarchy' ? 'omarchy' : '',
      ));
    }
    final list = found.isEmpty ? fallback : found;
    bool same(List a, List b) =>
        a.length == b.length &&
        [for (var i = 0; i < a.length; i++) a[i] == b[i]].every((x) => x);
    return same(list, fallback) ? null : list;
  }

  /// A program of a distribution package or another installer: on PATH, but
  /// not mise's shims and wrappers or ~/.local/bin, which can be stubs that
  /// install the agent at its first start (the checks above read those).
  bool onSystemPath(String command) => systemProgram(command) != null;

  Map<String, String> get _effectiveEnv =>
      helperEnvironment(files.identity.environment, files.identity.home);

  String? systemProgram(String command) {
    final env = _effectiveEnv;
    final data = env['MISE_DATA_DIR'] ?? '';
    final mise = p.isAbsolute(data)
        ? data
        : files.expand('~/.local/share/mise');
    final own = files.expand('~/.local/bin');
    final sep = Platform.isWindows ? ';' : ':';
    final folders = pathEnvValue(env)
        .split(sep)
        .where(
          (f) =>
              !p.equals(f, own) && !p.equals(f, mise) && !p.isWithin(mise, f),
        )
        .join(sep);
    return whichIn(command, folders);
  }

  static final _runsMise = RegExp(r'\bmise\s+(x|exec|use|install|where)\b');

  String get _miseData {
    final data = files.identity.environment['MISE_DATA_DIR'] ?? '';
    return p.isAbsolute(data) ? data : files.expand('~/.local/share/mise');
  }

  /// In mise's folder but not in a version it installed: its shims and
  /// command wrappers, which run mise.
  bool _miseLauncherFolder(String path) {
    final mise = _miseData;
    return (p.equals(path, mise) || p.isWithin(mise, path)) &&
        !p.isWithin(p.join(mise, 'installs'), path);
  }

  /// Python agents.lazy_launcher (omarchy-agent-usage-codex's
  /// is_lazy_launcher): a program that installs or updates what it stands
  /// for when started, so never one to run for a look: one of mise's shims
  /// or command wrappers, a link to mise itself, or a script whose first
  /// 4 KiB run mise (Omarchy's `mise use -g …` and `exec mise x …`). One
  /// whose head cannot be read counts as one. Nothing is started.
  bool lazyLauncher(String path) {
    if (_miseLauncherFolder(p.dirname(path))) return true;
    final String real;
    try {
      real = File(path).resolveSymbolicLinksSync();
    } on FileSystemException {
      return true;
    }
    if ((p.basename(real) == 'mise' ||
            Platform.isWindows &&
                p.basename(real).toLowerCase() == 'mise.exe') ||
        _miseLauncherFolder(p.dirname(real))) {
      return true;
    }
    final head = files.text(
      real,
      limit: 4096,
      portion: 'head',
      allowRootOwned: true,
    );
    return head == null || _runsMise.hasMatch(head);
  }

  /// Python agents.real_program (omarchy-agent-usage-codex's
  /// find_codex_binary, offline): the agent's installed program, never a
  /// launcher that would install or update it (lazyLauncher). The first on
  /// PATH (including Linux environment.d entries), then in ~/.local/bin and
  /// ~/.npm-global/bin; else the program in the version mise uses of one of
  /// [specs] (its folder's bin/, top, or command/ subfolder). Null when none
  /// is installed. Nothing is started.
  String? realProgram(String command, {Iterable<String> specs = const []}) {
    if (!RegExp(r'^[A-Za-z0-9][A-Za-z0-9._+\-]{0,63}$').hasMatch(command)) {
      return null;
    }
    final sep = Platform.isWindows ? ';' : ':';
    final folders = <String>{
      for (final f in pathEnvValue(_effectiveEnv).split(sep))
        if (p.isAbsolute(f)) p.normalize(f),
      files.expand('~/.local/bin'),
      files.expand('~/.npm-global/bin'),
    };
    for (final folder in folders) {
      if (_miseLauncherFolder(folder)) continue;
      final path = whichIn(command, folder);
      if (path != null && !lazyLauncher(path)) return path;
    }
    for (final spec in {...specs, command}) {
      final folder = miseInstall(spec, command: command);
      final version = folder == null ? '' : miseVersion(folder);
      if (version.isEmpty) continue;
      for (final bin in _miseBins(folder!, version, command)) {
        if (!FileSystemEntity.isDirectorySync(bin)) continue;
        final path = whichIn(command, bin);
        if (path != null && !lazyLauncher(path)) return path;
      }
    }
    return null;
  }

  bool _trustedProgram(String path, Adapter adapter) {
    if (lazyLauncher(path)) return false;
    final only = adapter.facts['package_only'] == true;
    final anything =
        (adapter.facts['own_install_counts'] ?? true) == true && !only;
    if (anything) return true;
    return proven(path, adapter.facts['install_marks'] as List? ?? const []);
  }

  /// Resolves the real executable for [adapter], honoring adapter
  /// `own_install_counts`, `package_only`, and `install_marks` constraints so
  /// an unrelated executable with the same name is never selected.
  String? resolveProgram(Adapter adapter) {
    final command = adapter.command;
    if (!RegExp(r'^[A-Za-z0-9][A-Za-z0-9._+\-]{0,63}$').hasMatch(command)) {
      return null;
    }
    final sep = Platform.isWindows ? ';' : ':';
    final folders = <String>{
      for (final f in pathEnvValue(_effectiveEnv).split(sep))
        if (p.isAbsolute(f)) p.normalize(f),
      files.expand('~/.local/bin'),
      files.expand('~/.npm-global/bin'),
    };
    for (final folder in folders) {
      if (_miseLauncherFolder(folder)) continue;
      final path = whichIn(command, folder);
      if (path != null && _trustedProgram(path, adapter)) return path;
    }
    if (adapter.facts['package_only'] != true) {
      for (final spec in {...miseSpecs(adapter), command}) {
        final folder = miseInstall(spec, command: command);
        final version = folder == null ? '' : miseVersion(folder);
        if (version.isEmpty) continue;
        for (final bin in _miseBins(folder!, version, command)) {
          if (!FileSystemEntity.isDirectorySync(bin)) continue;
          final path = whichIn(command, bin);
          if (path != null && _trustedProgram(path, adapter)) return path;
        }
      }
    }
    return null;
  }

  /// The mise tool specs an agent may be installed as: its wrapper's, its
  /// adapter's `spec` and the specs of its mise install ways.
  List<String> miseSpecs(Adapter adapter) => [
    ?wrapperSpec(adapter.command),
    if (adapter.facts['spec'] is String) adapter.facts['spec'] as String,
    for (final way in adapter.facts['install'] as List? ?? const [])
      if (way is Map && way['kind'] == 'mise' && way['spec'] is String)
        way['spec'] as String,
  ];

  /// Python agents.proven: the program at [path] is the agent's own (adapter
  /// fact install_marks): its real path (links followed) or, for a script of
  /// at most 4 KiB, its text names one of the marks ("~/" is the home
  /// folder; in a script's text also `$HOME/`, `${HOME}/` or `~/`). A script
  /// that runs mise is a stub that builds the agent at its first start, never
  /// proof. Nothing is started.
  bool proven(String? path, List marks) {
    if (marks.isEmpty || path == null) return false;
    final home = files.expand('~');
    final wanted = [
      for (final m in marks.whereType<String>())
        m.startsWith('~/') ? home + m.substring(1) : m,
    ];
    final spelled = [
      ...wanted,
      for (final m in marks.whereType<String>())
        if (m.startsWith('~/')) ...[
          m,
          '\$HOME${m.substring(1)}',
          '\${HOME}${m.substring(1)}',
        ],
    ];
    final String real;
    try {
      real = File(path).resolveSymbolicLinksSync();
    } on FileSystemException {
      return false; // gone, or a link to nothing
    }
    // Adapter marks use forward slashes even in Windows paths and npm shims.
    bool includesMark(String source, List<String> marks) {
      if (!Platform.isWindows) return marks.any(source.contains);
      String normalized(String text) =>
          text.replaceAll(r'\', '/').toLowerCase();
      return marks.map(normalized).any(normalized(source).contains);
    }

    if (includesMark(real, wanted)) return true;
    if (FileSystemEntity.typeSync(real) != FileSystemEntityType.file ||
        File(real).lengthSync() > 4096) {
      return false;
    }
    final text = files.text(real, limit: 4096, allowRootOwned: true);
    return text != null &&
        !_runsMise.hasMatch(text) &&
        includesMark(text, spelled);
  }

  /// Python agents.detect(): (installed, version, source) for one agent.
  (bool, String, String) detect(String command, Adapter? a) {
    if (Platform.isWindows && a != null) {
      return resolveProgram(a) != null ? (true, '', 'system') : (false, '', '');
    }
    if (a != null &&
        (a.facts.containsKey('installer') || a.facts.containsKey('download'))) {
      final version = installedVersion(command);
      if (version != null) {
        return (
          true,
          a.facts['short_version'] == true ? version.split('-').first : version,
          'own',
        );
      }
      if (ownInstall(command)) return (true, '', 'own');
      // Omarchy 4.6's package (antigravity-cli).
      final package = a.facts['package'] as String?;
      if (package != null) {
        final found = packageVersion(package);
        if (found != null) return (true, found, 'package');
      }
      // Its recipe may install through mise first (Antigravity CLI).
      final folder = miseInstall(
        a.facts['spec'] as String? ?? command,
        command: command,
      );
      if (folder != null) return (true, miseVersion(folder), 'mise');
      return _fallback(command, a, a.facts['spec'] as String? ?? command);
    }
    final only = a?.facts['package_only'] == true;
    // Any program by the name, or only one proven the agent's (package_only,
    // own_install_counts off)?
    final anything =
        a == null || (a.facts['own_install_counts'] ?? true) == true && !only;
    final marks = a?.facts['install_marks'] as List? ?? const [];
    final spec = wrapperSpec(command) ?? a?.facts['spec'] as String? ?? command;
    final folder = only ? null : miseInstall(spec, command: command);
    if (ownInstall(command) &&
        (anything || proven(files.expand('~/.local/bin/$command'), marks))) {
      return (
        true,
        folder == null ? linkVersion(command) : miseVersion(folder),
        'own',
      );
    }
    // After the user's own install in ~/.local/bin, before mise: the system
    // package (Omarchy 4.6 installs the agents this way).
    final package = a?.facts['package'] as String?;
    if (package != null) {
      final found = packageVersion(
        package,
        requireCommand: !anything && marks.isNotEmpty ? command : null,
      );
      if (found != null) return (true, found, 'package');
    }
    if (folder != null) return (true, miseVersion(folder), 'mise');
    return _fallback(command, a, only ? null : spec);
  }

  (bool, String, String) _fallback(
    String command,
    Adapter? adapter,
    String? spec,
  ) {
    final program = systemProgram(command);
    if (program != null &&
        (adapter == null || _trustedProgram(program, adapter))) {
      return (true, '', 'system');
    }
    if (Platform.isLinux && adapter != null) {
      final npm = whichIn(command, files.expand('~/.npm-global/bin'));
      if (npm != null && _trustedProgram(npm, adapter)) {
        return (true, '', 'system');
      }
      if (spec != null && miseRequest(spec) == 'latest') {
        final damaged = miseInstall(
          spec,
          command: command,
          includeDamaged: true,
        );
        if (damaged != null) return (true, miseVersion(damaged), 'mise');
      }
    }
    return (false, '', '');
  }

  /// The app's own version-folder install (install_ctl): `current` of
  /// `~/.local/bin/<command>`'s folder chain, marked `.maprisma`.
  String? installedVersion(String command) {
    final String target;
    try {
      target = Link(files.expand('~/.local/bin/$command')).targetSync();
    } on FileSystemException {
      return null;
    }
    var parent = p.dirname(target);
    while (parent != p.dirname(parent) && parent != '.') {
      if (p.basename(parent) == 'current') {
        final root = p.dirname(parent);
        if (!files.exists('$root/.maprisma') &&
            !files.exists('$root/.ai-agents-map')) {
          return null;
        }
        try {
          return Link(
            '$root/current',
          ).targetSync().replaceFirst(RegExp(r'^v+'), '');
        } on FileSystemException {
          return '';
        }
      }
      parent = p.dirname(parent);
    }
    return null;
  }

  /// Python agents.list_agents(): the desktop's offer plus the app's own
  /// agents, installed ones first (the default leading), each in offer order.
  List<AgentRecord> scan() {
    final chosen = desktop.name == 'omarchy'
        ? (files.text('~/.config/omarchy/defaults/agent', limit: 256) ?? '')
              .trim()
              .split('\n')
              .first
        : '';
    final isDefault = _agentName.hasMatch(chosen) ? chosen : '';
    final known = [...(desktopCatalog() ?? fallback)];
    final listed = {for (final k in known) k.$1};
    known.addAll([
      for (final a in adapters.where((a) => !_offered(a)))
        if (!listed.contains(a.command))
          (a.command, a.label, a.icon, _iconFont(a)),
    ]);
    final result = <AgentRecord>[];
    for (final (command, label, icon, font) in known) {
      final a = adapter(command);
      final (installed, version, source) = detect(command, a);
      result.add(
        AgentRecord(
          a ?? Adapter.unknown(command, label),
          name: a != null && a.fullName.isNotEmpty ? a.fullName : label,
          icon: icon.isEmpty ? robotIcon : icon,
          iconFont: font,
          installed: installed,
          version: version,
          source: source,
          isDefault: command == isDefault,
        ),
      );
    }
    final order = {
      for (var i = 0; i < result.length; i++) result[i].command: i,
    };
    result.sort((a, b) {
      if (a.installed != b.installed) return a.installed ? -1 : 1;
      if (a.isDefault != b.isDefault) return a.isDefault ? -1 : 1;
      return order[a.command]!.compareTo(order[b.command]!);
    });
    return result;
  }
}
