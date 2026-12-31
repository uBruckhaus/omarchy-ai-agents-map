import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:path/path.dart' as p;

import 'identity.dart';
import 'scan_files.dart';

typedef _Client = ({String name, String url, String? appId});

/// Desktop applications are independent of CLI agents and their credentials.
final class DesktopClients {
  DesktopClients(
    this.identity, {
    this.opener,
    this.systemData = const [
      '/usr/local/share',
      '/usr/share',
      '/var/lib/flatpak/exports/share',
    ],
  }) : _files = ScanFiles(identity);
  final AppIdentity identity;
  final ScanFiles _files;
  final bool Function(List<String>)? opener;
  final List<String> systemData;
  // A signed desktop adapter can coexist with the corresponding CLI.
  // Codex mode and ChatGPT share a single package on Omarchy.
  static String? clientId(Map facts) {
    if (!Platform.isLinux || facts['chat_app'] != true) return null;
    return switch ((facts['command'], facts['package'])) {
      ('claude-desktop', 'claude-desktop') => 'claude',
      ('chatgpt', 'openai-codex-desktop') => 'chatgpt',
      _ => null,
    };
  }

  static const _gio = '/usr/bin/gio';
  static const _bin = ['/usr/bin', '/usr/local/bin'];
  static const Map<String, _Client> _clients = {
    'codex': (
      name: 'Codex',
      url: 'https://chatgpt.com/codex',
      appId: 'com.openai.Codex',
    ),
    'chatgpt': (name: 'ChatGPT', url: 'https://chatgpt.com/', appId: null),
    'claude': (
      name: 'Claude',
      url: 'https://claude.ai/',
      appId: 'com.anthropic.Claude',
    ),
  };

  Map<String, dynamic> list(Map<String, dynamic> params) {
    if (params.isNotEmpty) {
      throw const FormatException('Unexpected client parameters');
    }
    final rows = <Map<String, dynamic>>[];
    if (Platform.isLinux) {
      for (final e in _clients.entries) {
        final file = _entry(e.key, e.value);
        rows.add({
          'id': e.key,
          'name': e.value.name,
          'web_url': e.value.url,
          'installed': file != null,
          if (e.key == 'codex' &&
              file != null &&
              p.basename(file) == 'chatgpt.desktop')
            'shared_app': 'ChatGPT',
        });
      }
    }
    return {'clients': rows};
  }

  Map<String, dynamic> launch(
    Map<String, dynamic> params, {
    required void Function(String) authorizeApp,
  }) {
    final id = params['id'];
    final target = params['target'];
    final client = _clients[id];
    if (params.length != 2 ||
        id is! String ||
        client == null ||
        (target != 'web' && target != 'desktop')) {
      throw const FormatException('Unknown client or destination');
    }
    if (!Platform.isLinux) return {'opened': false};
    final web = target == 'web';
    // Resolve again on click. Never substitute a web link for a missing app.
    final value = web ? client.url : _entry(id, client);
    if (value == null) return {'opened': false};
    // The dispatcher already checked the requested client. Also check the
    // desktop add-on when its command differs, on the same resolved entry.
    if (!web) {
      if (id == 'claude') authorizeApp('claude-desktop');
      if (id == 'codex' && p.basename(value) == 'chatgpt.desktop') {
        authorizeApp('chatgpt');
      }
    }
    final args = [_gio, web ? 'open' : 'launch', value];
    if (opener != null) return {'opened': opener!(args)};
    if (!_trusted(_gio, executable: true)) return {'opened': false};
    // Like other desktop launchers, report dispatch. Waiting on inherited
    // stdout/stderr can otherwise block the core for the lifetime of the app.
    unawaited(
      Process.start(
        _gio,
        args.skip(1).toList(),
        workingDirectory: identity.home,
        environment: {...identity.environment, 'PATH': _bin.join(':')},
        includeParentEnvironment: false,
        mode: ProcessStartMode.detached,
      ).then((_) {}, onError: (_) {}),
    );
    return {'opened': true};
  }

  String? _entry(String id, _Client client, {bool shared = false}) {
    final data = identity.root('XDG_DATA_HOME', '.local/share');
    final names = shared
        ? {'chatgpt'}
        : {id, client.name, '$id-desktop', ?client.appId};
    for (final dir in [data, '$data/flatpak/exports/share', ...systemData]) {
      for (final name in names) {
        var file = '$dir/applications/$name.desktop';
        try {
          // Flatpak exports point into the installed app's deployment.
          // Only launch a validated regular file within that exact app tree.
          if (dir.endsWith('/flatpak/exports/share') &&
              name == client.appId &&
              FileSystemEntity.isLinkSync(file)) {
            final tree = p.join(p.dirname(p.dirname(dir)), 'app', name);
            file = File(file).resolveSymbolicLinksSync();
            if (!p.isWithin(tree, file) ||
                !file.endsWith('/export/share/applications/$name.desktop')) {
              continue;
            }
          }
          if (!_trusted(file)) continue;
          final bytes = _files.bytes(
            file,
            limit: 64 * 1024,
            allowRootOwned: true,
          );
          if (bytes == null) continue;
          final fields = _desktopFields(utf8.decode(bytes));
          if (fields == null ||
              !{
                client.name,
                '${client.name} Desktop',
              }.contains(fields['Name'])) {
            continue;
          }
          // The combined Linux package explicitly registers the Codex scheme.
          // A generic ChatGPT installation alone does not imply Codex support.
          if (shared &&
              !(fields['MimeType'] ?? '')
                  .split(';')
                  .contains('x-scheme-handler/codex')) {
            continue;
          }
          final cmd = fields['Exec'] ?? '';
          if (fields.containsKey('X-Flatpak')) {
            if (name == client.appId &&
                fields['X-Flatpak'] == name &&
                _flatpak(cmd, name, id)) {
              return file;
            }
          } else if (_native(cmd, id, client.name)) {
            return file;
          }
        } on FileSystemException {
          continue;
        } on FormatException {
          continue;
        }
      }
    }
    if (id == 'codex') {
      return _entry('chatgpt', _clients['chatgpt']!, shared: true);
    }
    return null;
  }

  // Parse only the main group, as a conservative subset of desktop entries.
  Map<String, String>? _desktopFields(String text) {
    if (text.contains('\x00') || text.contains(RegExp(r'\r(?!\n)'))) {
      return null;
    }
    final fields = <String, String>{};
    var main = false;
    for (final raw in const LineSplitter().convert(text)) {
      final line = raw.trim();
      if (line.isEmpty || line.startsWith('#')) continue;
      if (line.startsWith('[')) {
        if (line == '[Desktop Entry]' && fields.isNotEmpty) return null;
        main = line == '[Desktop Entry]';
        continue;
      }
      if (!main) continue;
      final split = line.indexOf('=');
      if (split <= 0) return null;
      final key = line.substring(0, split).trim();
      if (fields.containsKey(key)) return null;
      fields[key] = line.substring(split + 1).trim();
    }
    if (fields['Type'] != 'Application' || fields.containsKey('Path')) {
      return null;
    }
    for (final key in ['Hidden', 'NoDisplay', 'Terminal', 'DBusActivatable']) {
      if ((fields[key] ?? 'false') != 'false') return null;
    }
    return fields;
  }

  bool _native(String command, String id, String name) {
    final match = RegExp(
      r'^("[^"]+"|[^ "\t]+)(?: +%[uUfF])?$',
    ).firstMatch(command);
    if (match == null) return false;
    final exe = match[1]!.replaceAll('"', '');
    if (!RegExp(r'^[a-zA-Z0-9_./+ -]+$').hasMatch(exe)) return false;
    final base = p.basename(exe);
    // Bare "codex" and "claude" are terminal programs.
    if (!{name, '$id-desktop', if (id == 'chatgpt') id}.contains(base)) {
      return false;
    }
    if (base == exe) {
      for (final dir in _bin) {
        final path = '$dir/$exe';
        if (!_files.posix.absent(path)) return _trusted(path, executable: true);
      }
      return false;
    }
    final folders = {
      ..._bin,
      p.join(identity.home, '.local/bin'),
      for (final folder in [name, id, '$id-desktop']) ...[
        '/opt/$folder',
        '/usr/lib/$folder',
      ],
    };
    return folders.contains(p.dirname(exe)) && _trusted(exe, executable: true);
  }

  bool _flatpak(String cmd, String app, String id) {
    final parts = cmd.split(' ');
    if (parts.length < 3 ||
        parts.first != '/usr/bin/flatpak' ||
        parts[1] != 'run') {
      return false;
    }
    var index = 2;
    while (index < parts.length &&
        {
          '--branch=stable',
          '--arch=x86_64',
          '--arch=aarch64',
          '--command=$id-desktop',
          '--file-forwarding',
        }.contains(parts[index])) {
      index++;
    }
    return index < parts.length &&
        parts[index] == app &&
        const {
          '',
          '%U',
          '%u',
          '@@u %U @@',
          '@@u %u @@',
        }.contains(parts.skip(index + 1).join(' ')) &&
        _trusted('/usr/bin/flatpak', executable: true);
  }

  bool _trusted(String path, {bool executable = false}) {
    if (!p.isAbsolute(path) ||
        path != p.normalize(path) ||
        path.contains('\x00')) {
      return false;
    }
    final posix = _files.posix;
    final stat = posix.lstatOwn(path);
    if (stat == null ||
        stat.mode & 0xf000 != 0x8000 ||
        stat.mode & 0x12 != 0 ||
        (stat.uid != 0 && stat.uid != posix.uid) ||
        (executable && stat.mode & (stat.uid == posix.uid ? 0x40 : 1) == 0)) {
      return false;
    }
    for (var dir = p.dirname(path); dir != '/'; dir = p.dirname(dir)) {
      final parent = posix.lstatOwn(dir);
      if (parent == null ||
          parent.mode & 0xf000 != 0x4000 ||
          (parent.uid != 0 && parent.uid != posix.uid) ||
          (parent.mode & 0x12 != 0 && parent.mode & 0x200 == 0)) {
        return false;
      }
    }
    return true;
  }
}
