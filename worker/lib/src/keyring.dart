import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'package:path/path.dart' as p;

/// Linux Secret Service (`libsecret` / `secret-tool`) keyring helpers for MCP
/// credentials.
///
/// Secrets are stored with structured attributes:
/// - `service`: `"maprisma"`
/// - `provider`: server or provider slug
/// - `entry`: credential or field slug
///
/// Saved configurations, diff previews, and undo backups store only the opaque
/// reference URI `keyring://maprisma/<provider>/<entry>` (or a runtime
/// lookup wrapper command for stdio servers), never the secret itself.
class KeyringException implements Exception {
  KeyringException(this.message);
  final String message;

  @override
  String toString() => message;
}

class KeyringEntry {
  const KeyringEntry({
    required this.ref,
    required this.provider,
    required this.entry,
    required this.label,
  });

  final String ref;
  final String provider;
  final String entry;
  final String label;

  Map<String, dynamic> toJson() => {
    'ref': ref,
    'provider': provider,
    'entry': entry,
    'label': label,
  };
}

class KeyringCtl {
  static const String service = 'maprisma';
  static const Duration timeout = Duration(seconds: 5);

  static final RegExp attrPattern = RegExp(r'^[A-Za-z0-9_.-]{1,64}$');
  static final RegExp envNamePattern = RegExp(
    r'^[A-Za-z_][A-Za-z0-9_-]{0,127}$',
  );
  static final RegExp uriPattern = RegExp(
    r'^keyring://maprisma/([A-Za-z0-9_.-]{1,64})/([A-Za-z0-9_.-]{1,64})$',
  );
  static final RegExp embeddedPattern = RegExp(
    r'keyring://maprisma/[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,64}',
  );

  static bool isRef(dynamic value) =>
      value is String && uriPattern.hasMatch(value);

  static bool containsRef(dynamic value) =>
      value is String && embeddedPattern.hasMatch(value);

  static (String provider, String entry) parseRef(String ref) {
    final match = uriPattern.firstMatch(ref.trim());
    if (match == null) {
      throw FormatException('Invalid keyring reference: $ref');
    }
    return (match.group(1)!, match.group(2)!);
  }

  static String makeRef(String provider, String entry) {
    if (!attrPattern.hasMatch(provider)) {
      throw const FormatException(
        'Keyring provider must use 1-64 characters: letters, digits, - _ .',
      );
    }
    if (!attrPattern.hasMatch(entry)) {
      throw const FormatException(
        'Keyring entry name must use 1-64 characters: letters, digits, - _ .',
      );
    }
    return 'keyring://$service/$provider/$entry';
  }

  static String _requireSecretTool({bool? isLinux, Map<String, String>? env}) {
    final linux = isLinux ?? Platform.isLinux;
    if (!linux) {
      throw KeyringException(
        'Keyring unavailable: Linux Secret Service (secret-tool) is only supported on Linux.',
      );
    }
    final environ = env ?? Platform.environment;
    if ((environ['DBUS_SESSION_BUS_ADDRESS'] ?? '').isEmpty) {
      throw KeyringException(
        'Keyring unavailable: no D-Bus session (DBUS_SESSION_BUS_ADDRESS is unset; '
        'unlock your keyring or run inside a desktop session).',
      );
    }
    return 'secret-tool';
  }

  static Future<String> store(
    String provider,
    String entry,
    String secret, {
    String? label,
    bool? isLinux,
    Map<String, String>? env,
  }) async {
    final ref = makeRef(provider, entry);
    if (secret.isEmpty || secret.contains('\x00') || secret.length > 8192) {
      throw const FormatException(
        'Secret value must be non-empty and at most 8192 characters without NUL bytes',
      );
    }
    final tool = _requireSecretTool(isLinux: isLinux, env: env);
    final rawLabel = (label ?? 'Maprisma: $provider/$entry').replaceAll(
      RegExp(r'[\r\n]'),
      ' ',
    );
    final displayLabel = rawLabel.length > 120
        ? rawLabel.substring(0, 120)
        : rawLabel;

    final Process proc;
    try {
      proc = await Process.start(tool, [
        'store',
        '--label',
        displayLabel,
        'service',
        service,
        'provider',
        provider,
        'entry',
        entry,
      ]);
    } on ProcessException catch (e) {
      throw KeyringException(
        'Keyring unavailable: secret-tool could not be started (${e.message}).',
      );
    }
    proc.stdin.write(secret);
    await proc.stdin.close();

    final stdoutFuture = proc.stdout.transform(utf8.decoder).join();
    final stderrFuture = proc.stderr.transform(utf8.decoder).join();
    final int code;
    try {
      code = await proc.exitCode.timeout(timeout);
    } on TimeoutException {
      proc.kill(ProcessSignal.sigkill);
      throw KeyringException(
        'Keyring store timed out after ${timeout.inSeconds}s '
        '(keyring may be locked or waiting on a prompt).',
      );
    }
    await stdoutFuture;
    final stderrText = await stderrFuture;
    if (code != 0) {
      final lines = stderrText.trim().split('\n');
      final detail = lines.isNotEmpty && lines.last.isNotEmpty
          ? lines.last
          : 'exit code $code';
      throw KeyringException(
        'Keyring store failed for $provider/$entry: $detail',
      );
    }
    return ref;
  }

  static Future<String> lookup(
    String ref, {
    bool? isLinux,
    Map<String, String>? env,
  }) async {
    final (provider, entry) = parseRef(ref);
    final tool = _requireSecretTool(isLinux: isLinux, env: env);
    final Process proc;
    try {
      proc = await Process.start(tool, [
        'lookup',
        'service',
        service,
        'provider',
        provider,
        'entry',
        entry,
      ]);
    } on ProcessException catch (e) {
      throw KeyringException(
        'Keyring unavailable: secret-tool could not be started (${e.message}).',
      );
    }
    final stdoutFuture = proc.stdout.transform(utf8.decoder).join();
    final stderrFuture = proc.stderr.transform(utf8.decoder).join();
    final int code;
    try {
      code = await proc.exitCode.timeout(timeout);
    } on TimeoutException {
      proc.kill(ProcessSignal.sigkill);
      throw KeyringException(
        'Keyring lookup timed out after ${timeout.inSeconds}s for $provider/$entry '
        '(keyring may be locked or waiting on a prompt).',
      );
    }
    final out = (await stdoutFuture).replaceFirst(RegExp(r'[\r\n]+$'), '');
    final stderrText = await stderrFuture;
    if (code != 0 || out.isEmpty) {
      final lines = stderrText.trim().split('\n');
      final detail = lines.isNotEmpty && lines.last.isNotEmpty
          ? lines.last
          : 'entry not found or keyring locked';
      throw KeyringException(
        'Keyring lookup failed for $provider/$entry: $detail',
      );
    }
    return out;
  }

  static Future<List<KeyringEntry>> listEntries({
    bool? isLinux,
    Map<String, String>? env,
  }) async {
    final tool = _requireSecretTool(isLinux: isLinux, env: env);
    final Process proc;
    try {
      proc = await Process.start(tool, ['search', '--all', 'service', service]);
    } on ProcessException catch (e) {
      throw KeyringException(
        'Keyring unavailable: secret-tool could not be started (${e.message}).',
      );
    }
    final stdoutFuture = proc.stdout.transform(utf8.decoder).join();
    final stderrFuture = proc.stderr.transform(utf8.decoder).join();
    final int code;
    try {
      code = await proc.exitCode.timeout(timeout);
    } on TimeoutException {
      proc.kill(ProcessSignal.sigkill);
      throw KeyringException(
        'Keyring search timed out after ${timeout.inSeconds}s '
        '(keyring may be locked or waiting on a prompt).',
      );
    }
    final out = await stdoutFuture;
    final stderrText = await stderrFuture;
    final entries = parseSearchOutput('$stderrText\n$out');
    if (code != 0 && code != 1) {
      final lines = stderrText.trim().split('\n');
      final detail = lines.isNotEmpty && lines.last.isNotEmpty
          ? lines.last
          : 'exit code $code';
      throw KeyringException('Keyring search failed: $detail');
    }
    if (code == 1 &&
        entries.isEmpty &&
        stderrText.split('\n').any((l) => l.startsWith('secret-tool:'))) {
      final lines = stderrText.trim().split('\n');
      throw KeyringException('Keyring search failed: ${lines.last}');
    }
    return entries;
  }

  static List<KeyringEntry> parseSearchOutput(String text) {
    final byRef = <String, KeyringEntry>{};
    var provider = '';
    var entry = '';
    var label = '';

    void flush() {
      if (attrPattern.hasMatch(provider) && attrPattern.hasMatch(entry)) {
        final ref = makeRef(provider, entry);
        byRef[ref] = KeyringEntry(
          ref: ref,
          provider: provider,
          entry: entry,
          label: label,
        );
      }
      provider = '';
      entry = '';
      label = '';
    }

    for (final raw in const LineSplitter().convert(text)) {
      final line = raw.trim();
      if (line.isEmpty) continue;
      if (line.startsWith('[') && line.endsWith(']')) {
        flush();
        continue;
      }
      final sep = line.indexOf(' = ');
      if (sep < 0) continue;
      final key = line.substring(0, sep);
      final value = line.substring(sep + 3);
      if (key == 'secret') continue;
      if (key == 'label') {
        label = value.length > 120 ? value.substring(0, 120) : value;
      } else if (key == 'attribute.provider') {
        provider = value;
      } else if (key == 'attribute.entry') {
        entry = value;
      }
    }
    flush();

    final list = byRef.values.toList()
      ..sort((a, b) {
        final pCmp = a.provider.toLowerCase().compareTo(
          b.provider.toLowerCase(),
        );
        return pCmp != 0
            ? pCmp
            : a.entry.toLowerCase().compareTo(b.entry.toLowerCase());
      });
    return list;
  }

  static Map<String, List<(String, String)>> entryRefs(
    Map<String, dynamic> entry,
  ) {
    final env = entry['env'] is Map ? entry['env'] as Map : const {};
    final headers = entry['headers'] is Map
        ? entry['headers'] as Map
        : const {};
    return {
      'env': [
        for (final e in env.entries)
          if (e.key is String && containsRef(e.value))
            (e.key as String, e.value as String),
      ],
      'headers': [
        for (final e in headers.entries)
          if (e.key is String && containsRef(e.value))
            (e.key as String, e.value as String),
      ],
    };
  }

  static bool hasRefs(Map<String, dynamic> entry) {
    final refs = entryRefs(entry);
    final args = entry['args'] is List ? entry['args'] as List : const [];
    return refs['env']!.isNotEmpty ||
        refs['headers']!.isNotEmpty ||
        args.any(containsRef);
  }

  static Future<Map<String, dynamic>> resolveEntry(
    Map<String, dynamic> entry, {
    bool? isLinux,
    Map<String, String>? envMap,
  }) async {
    if (!hasRefs(entry)) return entry;
    final env = Map<String, dynamic>.from(
      entry['env'] is Map ? entry['env'] as Map : const {},
    );
    for (final key in env.keys.toList()) {
      final value = env[key];
      if (isRef(value)) {
        env[key] = await lookup(value as String, isLinux: isLinux, env: envMap);
      }
    }
    final headers = Map<String, dynamic>.from(
      entry['headers'] is Map ? entry['headers'] as Map : const {},
    );
    for (final key in headers.keys.toList()) {
      final value = headers[key];
      if (isRef(value)) {
        headers[key] = await lookup(
          value as String,
          isLinux: isLinux,
          env: envMap,
        );
      }
    }
    return {...entry, 'env': env, 'headers': headers};
  }

  static String runnerCommand() {
    final exe = Platform.resolvedExecutable;
    final base = p.basename(exe).toLowerCase();
    if ((base == 'maprisma-core' || base == 'maprisma-core.exe') &&
        !exe.startsWith('/tmp/.mount_')) {
      return exe;
    }
    return 'maprisma-core';
  }

  /// Pure-Dart runtime lookup wrapper for `maprisma-core --keyring-exec`:
  /// `--ref VAR=keyring://maprisma/<provider>/<entry> ... -- <cmd> [args...]`
  static Future<int> exec(
    List<String> argv, {
    bool? isLinux,
    Map<String, String>? envMap,
  }) async {
    final refs = <(String, String)>[];
    var idx = 0;
    while (idx < argv.length) {
      final arg = argv[idx];
      if (arg == '--') {
        idx++;
        break;
      }
      if (arg == '--ref') {
        if (idx + 1 >= argv.length) {
          stderr.writeln(
            'maprisma-core --keyring-exec: missing value after --ref',
          );
          return 1;
        }
        final pair = argv[idx + 1];
        idx += 2;
        final eq = pair.indexOf('=');
        if (eq <= 0) {
          stderr.writeln(
            'maprisma-core --keyring-exec: invalid --ref argument',
          );
          return 1;
        }
        final varName = pair.substring(0, eq);
        final ref = pair.substring(eq + 1);
        if (!envNamePattern.hasMatch(varName) || !isRef(ref)) {
          stderr.writeln(
            'maprisma-core --keyring-exec: invalid --ref for $varName',
          );
          return 1;
        }
        refs.add((varName, ref));
      } else {
        stderr.writeln(
          'maprisma-core --keyring-exec: unexpected argument $arg',
        );
        return 1;
      }
    }
    if (idx > argv.length || (idx == argv.length && !argv.contains('--'))) {
      stderr.writeln("maprisma-core --keyring-exec: missing '--' separator");
      return 1;
    }
    final cmd = argv.sublist(idx);
    if (cmd.isEmpty || cmd.first.isEmpty) {
      stderr.writeln('maprisma-core --keyring-exec: missing target command');
      return 1;
    }
    final childEnv = Map<String, String>.from(envMap ?? Platform.environment);
    for (final (varName, ref) in refs) {
      try {
        childEnv[varName] = await lookup(ref, isLinux: isLinux, env: childEnv);
      } on KeyringException catch (e) {
        stderr.writeln('maprisma-core --keyring-exec: ${e.message}');
        return 1;
      }
    }
    Process? proc;
    ProcessSignal? pendingSignal;
    final sigSubs = <StreamSubscription<ProcessSignal>>[];
    void forwardSignal(ProcessSignal signal) {
      try {
        sigSubs.add(
          signal.watch().listen((sig) {
            if (proc != null) {
              proc.kill(sig);
            } else {
              pendingSignal ??= sig;
            }
          }),
        );
      } catch (_) {
        // Signal watching may be unsupported on this platform.
      }
    }

    if (!Platform.isWindows) {
      forwardSignal(ProcessSignal.sigterm);
    }
    forwardSignal(ProcessSignal.sigint);
    try {
      proc = await Process.start(
        cmd.first,
        cmd.sublist(1),
        environment: childEnv,
        mode: ProcessStartMode.inheritStdio,
      );
      if (pendingSignal != null) {
        proc.kill(pendingSignal!);
      }
      return await proc.exitCode;
    } on ProcessException catch (e) {
      stderr.writeln(
        'maprisma-core --keyring-exec: failed to start ${cmd.first}: ${e.message}',
      );
      return 1;
    } finally {
      for (final sub in sigSubs) {
        await sub.cancel();
      }
    }
  }
}
